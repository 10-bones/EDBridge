"""Plugin activation, trust verification, and target format mixin for BridgeApp."""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
from typing import Any

from edbridge.core.config import (
    PluginEntryConfig,
)
from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import (
    AlignmentReport,
    DestinationFormatSpec,
    default_destination_format,
)
from edbridge.core.permissions import (
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.registry import (
    inspect_plugin_ids_from_file,
)
from edbridge.core.remote_rpc import RemoteRpcPluginProxy
from edbridge.core.rpc_host import SubprocessPluginProxy
from edbridge.core.security import (
    PublisherSignatureBundle,
    TrustedPluginRecord,
    find_plugin_signature_file,
    verify_publisher_signature,
    verify_publisher_signature_for_path,
)
from edbridge.core.targets import Target

logger = logging.getLogger(__name__)

logger = logging.getLogger("edbridge.core.app")


class AppPluginsMixin:
    """Configured/default targets, plugin activation, trust checks, and format probing."""

    def _register_configured_targets(self) -> None:
        for target_id, tcfg in self.config.targets.items():
            self.targets.register(
                Target(
                    target_id=target_id,
                    plugin=tcfg.plugin,
                    enabled=tcfg.enabled,
                    tags=list(tcfg.tags),
                    settings=dict(tcfg.settings),
                )
            )

    async def _activate_plugin(
        self,
        plugin: BridgePlugin,
        pcfg: PluginEntryConfig | None,
        *,
        trust_report: AlignmentReport,
        require_manifest: bool,
    ) -> None:
        perms = (
            pcfg.permissions
            if (pcfg and pcfg.permissions is not None)
            else list(plugin.default_permissions)
        )
        guard = PermissionGuard(plugin.plugin_id, perms)
        bus_session = self.session_keys.issue_bus_session(plugin.plugin_id)
        ctx = PluginContext(
            plugin_id=plugin.plugin_id,
            settings=dict(pcfg.settings) if pcfg else {},
            guard=guard,
            state=ScopedState(guard, self.state),
            bus=ScopedEventBus(
                guard,
                self.bus,
                session_manager=self.session_keys,
                bus_session=bus_session,
            ),
            timers=ScopedTimers(guard, self.timers),
            logger=logging.getLogger(f"edbridge.plugins.{plugin.plugin_id}"),
            targets=self.targets,
            network_policy=self.config.effective_network_policy(),
        )
        await plugin.initialize(ctx)
        report = self.registry.register_plugin_with_alignment(
            plugin,
            granted_permissions=set(perms),
            settings=ctx.settings,
            require_manifest=require_manifest,
        )
        for warn in trust_report.warnings:
            report.add_warning(warn)

    def _resolve_subprocess_spec(self, raw_spec: str) -> str:
        spec = raw_spec.strip()
        if not spec or ":" in spec:
            return spec
        p = Path(spec)
        if not p.is_absolute() and self.config_path is not None:
            candidate = self.config_path.parent / p
            if candidate.exists():
                return str(candidate)
        return spec

    async def _pre_verify_dropin_plugin_file(
        self, entry: Path
    ) -> tuple[bool, str, dict[str, Any], str]:
        """Verify cryptographic trust for a drop-in ``plugin.py`` BEFORE executing/importing it."""
        candidate_ids = inspect_plugin_ids_from_file(entry)
        fallback_id = candidate_ids[0] if candidate_ids else entry.parent.name
        is_strict = self.config.app.plugin_trust_mode == "strict"

        # 1. Check detached Ed25519 signature (plugin.sig.json)
        sig_path = entry.parent / "plugin.sig.json"
        untrusted_note = ""
        if sig_path.is_file():
            try:
                bundle = PublisherSignatureBundle.model_validate_json(
                    sig_path.read_text(encoding="utf-8")
                )
            except Exception as exc:
                msg = f"Malformed plugin.sig.json for '{fallback_id}': {exc}"
                return False, fallback_id, {"status": "tampered", "detail": msg}, msg
            if bundle.plugin_id not in candidate_ids:
                candidate_ids.append(bundle.plugin_id)
            pub_rec = await self.state.get_trusted_publisher(bundle.key_id)
            if pub_rec is not None:
                ok_sig, reason = verify_publisher_signature_for_path(
                    bundle, entry, pub_rec["public_key_pem"]
                )
                if ok_sig:
                    return (
                        True,
                        bundle.plugin_id,
                        {"status": "publisher_signed", "detail": reason},
                        "",
                    )
                return (
                    False,
                    bundle.plugin_id,
                    {
                        "status": "tampered",
                        "detail": reason,
                        "publisher": bundle.publisher,
                        "key_id": bundle.key_id,
                    },
                    f"Ed25519 publisher signature failed: {reason}",
                )
            untrusted_note = (
                f"Signed by unpinned publisher '{bundle.publisher}' ({bundle.key_id}); "
                "pin their public key with 'edbridge trust-key'"
            )

        # 2. Check local HMAC-SHA256 trust registry pin
        if self.registry_signer is not None:
            for cid in candidate_ids or [fallback_id]:
                raw_rec = await self.state.get_trusted_plugin(cid)
                if raw_rec is None:
                    continue
                record = TrustedPluginRecord.model_validate(raw_rec)
                ok_rec, reason = self.registry_signer.verify_record_for_path(
                    record, entry, expected_plugin_id=cid
                )
                if ok_rec:
                    return True, cid, {"status": "signed", "detail": reason}, ""
                return (
                    False,
                    cid,
                    {"status": "tampered", "detail": reason},
                    f"Signed registry verification failed: {reason}",
                )

        if is_strict:
            detail = (
                untrusted_note
                or "Run 'edbridge trust-plugin <spec>' or 'edbridge trust-key <pub.pem>'"
            )
            msg = (
                f"Unsigned external plugin '{fallback_id}' blocked in strict trust mode "
                f"({detail})"
            )
            return False, fallback_id, {"status": "unsigned", "detail": detail}, msg
        return True, fallback_id, {"status": "unsigned", "detail": "warn mode"}, ""

    async def _verify_declarative_subprocess_trust(
        self, pid: str, pcfg: PluginEntryConfig, resolved_spec: str
    ) -> tuple[bool, dict[str, Any], str]:
        """Verify trust for a declarative subprocess plugin BEFORE spawning a child process."""
        is_strict = self.config.app.plugin_trust_mode == "strict"
        if pcfg.command:
            if is_strict:
                msg = (
                    f"Unsigned subprocess command plugin '{pid}' blocked in strict trust mode"
                )
                return False, {"status": "unsigned", "detail": msg}, msg
            return (
                True,
                {"status": "subprocess", "detail": f"isolated command ({pcfg.command[0]})"},
                "",
            )

        spec_path = Path(resolved_spec)
        if spec_path.is_file():
            raw_rec = await self.state.get_trusted_plugin(pid)
            if raw_rec is not None and self.registry_signer is not None:
                record = TrustedPluginRecord.model_validate(raw_rec)
                ok_rec, reason = self.registry_signer.verify_record_for_path(
                    record, spec_path, expected_plugin_id=pid
                )
                if ok_rec:
                    return (
                        True,
                        {
                            "status": "signed",
                            "detail": f"verified local pin ({pcfg.spec})",
                            "signed_at": record.signed_at,
                            "signed_by": record.signed_by,
                        },
                        "",
                    )
                msg = f"Subprocess plugin '{pid}' local trust verification failed: {reason}"
                return False, {"status": "tampered", "detail": msg}, msg
            sig_path = spec_path.parent / "plugin.sig.json"
            if sig_path.is_file():
                try:
                    bundle = PublisherSignatureBundle.model_validate_json(
                        sig_path.read_text(encoding="utf-8")
                    )
                except Exception as exc:
                    msg = f"Malformed plugin.sig.json for subprocess plugin '{pid}': {exc}"
                    return False, {"status": "tampered", "detail": msg}, msg
                pub_rec = await self.state.get_trusted_publisher(bundle.key_id)
                if pub_rec is not None:
                    ok_sig, reason = verify_publisher_signature_for_path(
                        bundle, spec_path, pub_rec["public_key_pem"], expected_plugin_id=pid
                    )
                    if not ok_sig:
                        msg = (
                            f"Subprocess plugin '{pid}' Ed25519 publisher signature failed: "
                            f"{reason}"
                        )
                        return False, {"status": "tampered", "detail": msg}, msg
                    return (
                        True,
                        {
                            "status": "publisher_signed",
                            "detail": f"publisher signed ({bundle.publisher})",
                            "publisher": bundle.publisher,
                            "key_id": bundle.key_id,
                            "signed_at": bundle.signed_at,
                        },
                        "",
                    )

        if is_strict:
            msg = (
                f"Unsigned subprocess plugin '{pid}' blocked in strict trust mode "
                "(pin with 'edbridge trust-plugin' or 'edbridge trust-key')"
            )
            return False, {"status": "unsigned", "detail": msg}, msg
        return True, {"status": "subprocess", "detail": f"isolated spec ({pcfg.spec})"}, ""

    async def _initialize_and_register_plugins(self) -> None:
        """Single canonical pathway to verify trust, initialize, register, and align all plugins."""
        handled_ids: set[str] = set()

        for plugin in self._plugin_instances:
            pid = plugin.plugin_id
            pcfg = self.config.plugins.get(pid)
            if pcfg is not None and not pcfg.enabled:
                handled_ids.add(pid)
                continue
            if pcfg is not None and pcfg.isolation == "remote":
                # Handled by declarative remote loader below rather than running in-process
                continue
            handled_ids.add(pid)

            # Verify cryptographic trust BEFORE executing initialize(), register(), or spawning
            trust_report = AlignmentReport(plugin_id=pid)
            trust_info = await self._verify_plugin_trust(plugin, trust_report)
            if not trust_report.ok or trust_info.get("status") == "tampered":
                self.registry.alignments[pid] = trust_report
                logger.warning(
                    "Blocked plugin '%s' before initialize/register (%s): %s",
                    pid,
                    trust_info.get("status", "untrusted"),
                    "; ".join(trust_report.errors) or trust_info.get("detail", ""),
                )
                continue

            active_plugin: BridgePlugin = plugin
            spawned_proxy: BridgePlugin | None = None
            if (
                pcfg is not None
                and pcfg.isolation == "subprocess"
                and not isinstance(plugin, SubprocessPluginProxy)
            ):
                if self.config.app.plugin_trust_mode == "strict" and (
                    pcfg.command or pcfg.spec.strip()
                ):
                    err_report = AlignmentReport(plugin_id=pid)
                    err_report.add_error(
                        f"Overriding command/spec for discovered plugin '{pid}' is blocked "
                        "in strict trust mode"
                    )
                    self.registry.alignments[pid] = err_report
                    self._plugin_trust_status[pid] = {
                        "status": "unsigned",
                        "detail": err_report.errors[0],
                    }
                    continue
                try:
                    if pcfg.command:
                        spawned_proxy = await SubprocessPluginProxy.probe_and_create(
                            pcfg.command,
                            timeout=pcfg.timeout_seconds,
                            cwd=self.config_path.parent if self.config_path else None,
                        )
                    else:
                        spec = self._resolve_subprocess_spec(pcfg.spec)
                        if not spec:
                            src_file = inspect.getsourcefile(type(plugin))
                            if not src_file:
                                raise RuntimeError(
                                    f"Cannot determine source file to isolate plugin '{pid}'"
                                )
                            spec = src_file
                        spawned_proxy = await SubprocessPluginProxy.from_python_spec(
                            spec,
                            timeout=pcfg.timeout_seconds,
                            cwd=self.config_path.parent if self.config_path else None,
                        )
                    if spawned_proxy.plugin_id != pid:
                        raise ValueError(
                            f"Isolated subprocess plugin_id '{spawned_proxy.plugin_id}' "
                            f"does not match configured plugin '{pid}'"
                        )
                    active_plugin = spawned_proxy
                except Exception as exc:
                    if spawned_proxy is not None:
                        await spawned_proxy.stop()
                    err_detail = str(exc).strip() or type(exc).__name__
                    err_report = AlignmentReport(plugin_id=pid)
                    err_report.add_error(f"Subprocess isolation startup failed: {err_detail}")
                    self.registry.alignments[pid] = err_report
                    logger.warning(
                        "Failed to spawn isolated subprocess plugin '%s': %s", pid, err_detail
                    )
                    continue

            try:
                await self._activate_plugin(
                    active_plugin,
                    pcfg,
                    trust_report=trust_report,
                    require_manifest=pid in self._external_plugin_ids,
                )
                self._plugin_config_keys[active_plugin.plugin_id] = pid
                reg_rep = self.registry.alignments.get(active_plugin.plugin_id)
                if spawned_proxy is not None and reg_rep is not None and not reg_rep.ok:
                    await spawned_proxy.stop()
            except Exception as exc:
                if spawned_proxy is not None:
                    await spawned_proxy.stop()
                err_detail = str(exc).strip() or type(exc).__name__
                err_report = AlignmentReport(plugin_id=pid)
                err_report.add_error(f"Plugin activation failed: {err_detail}")
                self.registry.alignments[pid] = err_report
                logger.warning("Failed to activate plugin '%s': %s", pid, err_detail)

        # Declarative subprocess or remote network plugins declared directly in config.plugins
        for pid, pcfg in self.config.plugins.items():
            if pid in handled_ids or not pcfg.enabled or pcfg.isolation == "in_process":
                continue

            if pcfg.isolation == "subprocess":
                trust_report = AlignmentReport(plugin_id=pid)
                proxy: BridgePlugin | None = None
                try:
                    resolved_spec = (
                        self._resolve_subprocess_spec(pcfg.spec) if pcfg.spec.strip() else ""
                    )
                    if not pcfg.command and not resolved_spec:
                        raise ValueError(
                            f"Subprocess plugin '{pid}' must specify 'spec' or 'command'"
                        )
                    ok_trust, trust_meta, trust_err = (
                        await self._verify_declarative_subprocess_trust(pid, pcfg, resolved_spec)
                    )
                    self._plugin_trust_status[pid] = trust_meta
                    if not ok_trust:
                        trust_report.add_error(trust_err)
                        self.registry.alignments[pid] = trust_report
                        logger.warning(trust_err)
                        continue
                    if pcfg.command:
                        proxy = await SubprocessPluginProxy.probe_and_create(
                            pcfg.command,
                            timeout=pcfg.timeout_seconds,
                            cwd=self.config_path.parent if self.config_path else None,
                        )
                    else:
                        proxy = await SubprocessPluginProxy.from_python_spec(
                            resolved_spec,
                            timeout=pcfg.timeout_seconds,
                            cwd=self.config_path.parent if self.config_path else None,
                        )
                    if proxy.plugin_id != pid:
                        raise ValueError(
                            f"Subprocess manifest plugin_id '{proxy.plugin_id}' "
                            f"must match config.plugins key '{pid}'"
                        )
                    if proxy.plugin_id in self.registry.plugins:
                        raise ValueError(
                            f"Subprocess plugin_id '{proxy.plugin_id}' collides with loaded plugin"
                        )
                    self._plugin_trust_status[proxy.plugin_id] = trust_meta
                    await self._activate_plugin(
                        proxy, pcfg, trust_report=trust_report, require_manifest=True
                    )
                    reg_rep = self.registry.alignments.get(proxy.plugin_id)
                    if reg_rep is not None and not reg_rep.ok:
                        await proxy.stop()
                    else:
                        self._plugin_config_keys[proxy.plugin_id] = pid
                except Exception as exc:
                    if proxy is not None:
                        await proxy.stop()
                    err_detail = str(exc).strip() or type(exc).__name__
                    err_report = AlignmentReport(plugin_id=pid)
                    err_report.add_error(f"Subprocess plugin '{pid}' failed: {err_detail}")
                    self.registry.alignments[pid] = err_report
                    self._plugin_trust_status[pid] = {"status": "error", "detail": err_detail}
                    logger.warning("Failed to load subprocess plugin '%s': %s", pid, err_detail)

            elif pcfg.isolation == "remote":
                trust_report = AlignmentReport(plugin_id=pid)
                has_secret = bool(pcfg.webhook_secret.strip())
                if self.config.app.plugin_trust_mode == "strict" and not has_secret:
                    msg = (
                        f"Unsigned remote plugin '{pid}' blocked in strict trust mode "
                        "(configure webhook_secret)"
                    )
                    trust_report.add_error(msg)
                    self.registry.alignments[pid] = trust_report
                    self._plugin_trust_status[pid] = {
                        "status": "remote_unsigned",
                        "detail": msg,
                        "endpoint": pcfg.endpoint,
                    }
                    logger.warning(msg)
                    continue
                if not has_secret:
                    trust_report.add_warning(
                        f"Remote plugin '{pid}' has no webhook_secret configured (unsigned RPC)"
                    )
                remote_proxy: RemoteRpcPluginProxy | None = None
                try:
                    remote_proxy = await RemoteRpcPluginProxy.probe_and_create(
                        pcfg.endpoint,
                        webhook_secret=pcfg.webhook_secret,
                        network_policy=self.config.effective_network_policy(),
                        timeout=pcfg.timeout_seconds,
                        plugin_id_hint=pid,
                    )
                    if remote_proxy.plugin_id != pid:
                        raise ValueError(
                            f"Remote manifest plugin_id '{remote_proxy.plugin_id}' "
                            f"must match config.plugins key '{pid}'"
                        )
                    if remote_proxy.plugin_id in self.registry.plugins:
                        raise ValueError(
                            f"Remote plugin_id '{remote_proxy.plugin_id}' collides with "
                            "loaded plugin"
                        )
                    trust_meta = {
                        "status": "remote_signed" if has_secret else "remote_unsigned",
                        "detail": f"remote RPC ({pcfg.endpoint})",
                        "endpoint": pcfg.endpoint,
                    }
                    self._plugin_trust_status[remote_proxy.plugin_id] = trust_meta
                    self._plugin_trust_status[pid] = trust_meta
                    await self._activate_plugin(
                        remote_proxy, pcfg, trust_report=trust_report, require_manifest=True
                    )
                    reg_rep = self.registry.alignments.get(remote_proxy.plugin_id)
                    if reg_rep is not None and not reg_rep.ok:
                        await remote_proxy.stop()
                    else:
                        self._plugin_config_keys[remote_proxy.plugin_id] = pid
                except Exception as exc:
                    if remote_proxy is not None:
                        await remote_proxy.stop()
                    err_detail = str(exc).strip() or type(exc).__name__
                    err_report = AlignmentReport(plugin_id=pid)
                    err_report.add_error(f"Remote plugin '{pid}' failed: {err_detail}")
                    self.registry.alignments[pid] = err_report
                    self._plugin_trust_status[pid] = {
                        "status": "remote_error",
                        "detail": err_detail,
                        "endpoint": pcfg.endpoint,
                    }
                    logger.warning(
                        "Failed to connect remote plugin '%s' (%s): %s",
                        pid,
                        pcfg.endpoint,
                        err_detail,
                    )

        self.registry.validate_all_alignments()
        await self._resolve_destination_formats()
        self._register_default_targets()
        self._plugin_formatter_names = set(self.registry.formatters.keys())
        self._load_templates()

    async def _resolve_destination_formats(self) -> None:
        """Initialize DestinationFormatSpecs from plugin manifests, querying sinks if missing."""
        resolved: dict[str, DestinationFormatSpec] = dict(self.registry.destination_formats())
        for sink_type, sink in self.registry.sinks.items():
            if sink_type in resolved:
                continue
            sample_settings: dict[str, Any] = {}
            for dcfg in self.config.destinations.values():
                if dcfg.plugin == sink_type and dcfg.enabled:
                    sample_settings = dict(dcfg.settings)
                    break
            queried: DestinationFormatSpec | None = None
            try:
                queried = await sink.query_format_spec(sample_settings)
            except Exception as exc:
                logger.debug("Format query failed for sink '%s': %s", sink_type, exc)
            if queried is not None:
                resolved[sink_type] = queried.model_copy(update={"source": "queried"})
            else:
                resolved[sink_type] = default_destination_format(sink_type)
        self._destination_formats = resolved
        self._instance_destination_formats = {}

    def get_destination_format(self, target: str) -> DestinationFormatSpec | None:
        """Resolve a DestinationFormatSpec by configured destination_id or sink type."""
        key = (target or "").strip()
        if not key:
            return None
        if key in self._instance_destination_formats:
            return self._instance_destination_formats[key]
        dcfg = self.config.destinations.get(key)
        if dcfg is not None:
            return self._destination_formats.get(dcfg.plugin) or default_destination_format(
                dcfg.plugin
            )
        return self._destination_formats.get(key)

    async def probe_destination_format(self, destination_id: str) -> dict[str, Any]:
        """Actively query a configured destination's server for live format capabilities."""
        dcfg = self.config.destinations.get(destination_id)
        if dcfg is None:
            raise KeyError(f"Unknown destination '{destination_id}'")
        sink = self.registry.sinks.get(dcfg.plugin)
        queried: DestinationFormatSpec | None = None
        if sink is not None:
            try:
                queried = await sink.query_format_spec(dict(dcfg.settings))
            except Exception as exc:
                logger.debug("Live format probe failed for '%s': %s", destination_id, exc)
        if queried is not None:
            spec = queried.model_copy(update={"source": "queried"})
            self._instance_destination_formats[destination_id] = spec
            return {"ok": True, "queried": True, "format": spec.model_dump(mode="json")}
        fallback = self.get_destination_format(destination_id) or default_destination_format(
            dcfg.plugin
        )
        return {
            "ok": True,
            "queried": False,
            "format": fallback.model_dump(mode="json"),
            "note": "Server does not expose live format introspection; using plugin metadata.",
        }

    async def _start_aligned_plugins(self) -> None:
        """Start only plugins that passed alignment & trust verification."""
        for pid, plugin in self.registry.plugins.items():
            report = self.registry.alignments.get(pid)
            if report is not None and not report.ok:
                logger.warning(
                    "Skipping start() for misaligned plugin '%s': %s",
                    pid,
                    "; ".join(report.errors),
                )
                continue
            await plugin.start()

    async def _verify_plugin_trust(
        self, plugin: BridgePlugin, report: AlignmentReport
    ) -> dict[str, Any]:
        """Verify a plugin via Ed25519 publisher signature or local HMAC trust registry."""
        pid = plugin.plugin_id
        is_external = pid in self._external_plugin_ids

        # 0. Plugin already covered by an Ed25519-verified parent Bridge Pack tree hash
        if pid in self._pack_verified_plugins:
            info = dict(self._pack_verified_plugins[pid])
            self._plugin_trust_status[pid] = info
            return info

        # 1. Check detached RFC 8032 Ed25519 publisher signature (plugin.sig.json)
        sig_file = find_plugin_signature_file(plugin)
        untrusted_publisher_note = ""
        if sig_file is not None:
            try:
                bundle = PublisherSignatureBundle.model_validate_json(
                    sig_file.read_text(encoding="utf-8")
                )
            except Exception as exc:
                info = {
                    "status": "tampered",
                    "detail": f"Malformed plugin.sig.json: {exc}",
                }
                report.add_error(f"Invalid Ed25519 signature file for '{pid}': {exc}")
                self._plugin_trust_status[pid] = info
                return info

            pub_rec = await self.state.get_trusted_publisher(bundle.key_id)
            if pub_rec is not None:
                ok, reason = verify_publisher_signature(
                    bundle, plugin, pub_rec["public_key_pem"]
                )
                if ok:
                    info = {
                        "status": "publisher_signed",
                        "detail": reason,
                        "publisher": bundle.publisher,
                        "key_id": bundle.key_id,
                        "signed_at": bundle.signed_at,
                    }
                    self._plugin_trust_status[pid] = info
                    return info
                info = {
                    "status": "tampered",
                    "detail": reason,
                    "publisher": bundle.publisher,
                    "key_id": bundle.key_id,
                    "signed_at": bundle.signed_at,
                }
                report.add_error(f"Ed25519 publisher signature failed: {reason}")
                self._plugin_trust_status[pid] = info
                return info
            untrusted_publisher_note = (
                f"Signed by unpinned publisher '{bundle.publisher}' ({bundle.key_id}); "
                "pin their public key with 'edbridge trust-key'"
            )

        # 2. Check local HMAC-SHA256 trust registry pin
        raw_rec = await self.state.get_trusted_plugin(pid)
        if raw_rec is not None and self.registry_signer is not None:
            record = TrustedPluginRecord.model_validate(raw_rec)
            ok, reason = self.registry_signer.verify_record(record, plugin)
            if ok:
                info = {
                    "status": "signed",
                    "detail": reason,
                    "signed_at": record.signed_at,
                    "signed_by": record.signed_by,
                }
            else:
                info = {
                    "status": "tampered",
                    "detail": reason,
                    "signed_at": record.signed_at,
                    "signed_by": record.signed_by,
                }
                report.add_error(f"Signed registry verification failed: {reason}")
        elif not is_external:
            info = {"status": "builtin", "detail": "host-bundled"}
        else:
            detail = (
                untrusted_publisher_note
                or "Run 'edbridge trust-plugin <spec>' or 'edbridge trust-key <pub.pem>'"
            )
            info = {"status": "unsigned", "detail": detail}
            if self.config.app.plugin_trust_mode == "strict":
                report.add_error(
                    f"Unsigned external plugin '{pid}' blocked in strict trust mode ({detail})"
                )
            else:
                report.add_warning(f"Unsigned external plugin '{pid}' ({detail})")

        self._plugin_trust_status[pid] = info
        return info

    def _register_default_targets(self) -> None:
        """Register zero-config default data sources for enabled plugins when not overridden."""
        for plugin in self.registry.plugins.values():
            try:
                defaults = plugin.default_targets()
            except Exception:
                logger.exception("default_targets() failed for plugin '%s'", plugin.plugin_id)
                continue
            for t in defaults:
                if self.targets.get(t.target_id) is not None:
                    continue
                if self.targets.find_by_plugin(t.plugin):
                    continue
                t.metadata.setdefault("auto", True)
                self.targets.register(t)
