"""BridgeApp: single Application Control Facade shared by all Access Interfaces."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from edbridge import __version__
from edbridge.ai.orchestrator import AiOrchestrator
from edbridge.core.api_analyzer import analyze_target_url
from edbridge.core.auth import (
    AuthService,
    generate_token,
    validate_http_deployment_security,
)
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    BridgeConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.config_manager import ConfigManager
from edbridge.core.events import ExecutionResult, InternalEvent, TriggerMode
from edbridge.core.extensions import ExtensionManifest, ExtensionRegistry
from edbridge.core.interfaces import PLUGIN_API_VERSION, AccessInterface, BridgePlugin
from edbridge.core.manifest import (
    AlignmentReport,
    DestinationFormatSpec,
    default_destination_format,
)
from edbridge.core.packs import (
    MAX_EBPACK_BYTES,
    PACK_SIGNATURE_FILENAME,
    LoadedPack,
    PackRegistry,
    PackSignatureBundle,
    _safe_rel_path,
    build_companion_archive,
    build_pack_archive,
    discover_directory_pack_sources,
    discover_entrypoint_packs,
    hash_pack_directory,
    inspect_ebpack_bytes,
    load_pack_manifest,
    load_pack_plugin_classes,
    load_pack_recipe,
    render_companion_config,
    verify_pack_signature,
)
from edbridge.core.permissions import (
    InterfaceContext,
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import (
    PluginRegistry,
    discover_directory_plugin_files,
    discover_entrypoint_plugins,
    inspect_plugin_ids_from_file,
    load_plugin_classes_from_file,
)
from edbridge.core.remote_rpc import RemoteRpcPluginProxy
from edbridge.core.rpc_host import SubprocessPluginProxy
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.security import (
    BusSession,
    PublisherSignatureBundle,
    RegistrySigner,
    SessionKeyManager,
    SignalSecurityError,
    TrustedPluginRecord,
    encode_standard_webhook_secret,
    find_plugin_signature_file,
    resolve_registry_signer,
    verify_publisher_signature,
    verify_publisher_signature_for_path,
)
from edbridge.core.state import StateStore, _run_cleanup_shielded, validate_external_message_id
from edbridge.core.stream import StreamHub
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.templates import ReportTemplate, TemplateFormatter
from edbridge.core.timers import TimerService

logger = logging.getLogger(__name__)


class BridgeApp:
    """Orchestrates lifecycle and exposes the control contract to Access Interfaces."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        plugins: list[BridgePlugin] | None = None,
        packs: list[Path | str] | None = None,
        extensions: list[ExtensionManifest] | None = None,
        interfaces: list[AccessInterface] | None = None,
        discover_entrypoints: bool = False,
        discover_directory_packs: bool | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.config_manager = ConfigManager(config_path) if config_path is not None else None
        db_path = config.app.database_path
        if db_path != ":memory:" and config_path is not None:
            resolved_db = Path(db_path)
            if not resolved_db.is_absolute():
                db_path = str(config_path.parent / resolved_db)
        self.state = StateStore(db_path)
        self._reload_lock = asyncio.Lock()
        self.config_lock = asyncio.Lock()
        self._outbox_lock = asyncio.Lock()
        self._last_prune_monotonic: float = 0.0
        self.auth = AuthService(self.state)
        self.session_keys = SessionKeyManager()
        self.registry_signer: RegistrySigner | None = None
        self._host_bus_session: BusSession | None = None
        self.bus = EventBus(
            session_manager=self.session_keys,
            require_signed=config.app.require_signed_bus,
            max_concurrency=config.app.bus_max_concurrency,
            handler_timeout_seconds=config.app.bus_handler_timeout_seconds,
        )
        self.timers = TimerService()
        self.targets = TargetRegistry()
        self.registry = PluginRegistry()
        self.packs = PackRegistry()
        self.stream_hub = StreamHub()
        self.bus.add_observer(self._on_bus_event_for_stream)
        self.ai = AiOrchestrator(self)
        self._explicit_pack_dirs: list[Path] = [Path(p).resolve() for p in (packs or [])]
        self._pack_verified_plugins: dict[str, dict[str, Any]] = {}
        self._plugin_trust_status: dict[str, dict[str, Any]] = {}
        self._plugin_config_keys: dict[str, str] = {}
        self._destination_formats: dict[str, DestinationFormatSpec] = {}
        self._instance_destination_formats: dict[str, DestinationFormatSpec] = {}
        self.extensions = ExtensionRegistry(extensions)
        self.templates: dict[str, ReportTemplate] = {}
        self._plugin_formatter_names: set[str] = set()
        self._runtime_ready = asyncio.Event()
        self._runtime_ready.set()
        self._runtime_degraded: bool = False
        self._keep_closed_on_reload_error: bool = False
        self._active_generation_readers: int = 0
        self._readers_drained = asyncio.Event()
        self._readers_drained.set()
        self._published_snapshot: (
            tuple[BridgeConfig, Pipeline, RouteScheduler, TargetRegistry, set[str], Any] | None
        ) = None
        self._active_deliveries: set[str] = set()
        self._delivery_wake_task: asyncio.Task[None] | None = None
        self._delivery_wake_pending: bool = False
        self._update_check_lock = asyncio.Lock()
        self._cached_update_status: dict[str, Any] | None = None
        self._suppress_reload_stream_refresh: bool = False
        self.pipeline = Pipeline(
            self.registry,
            self.targets,
            config.destinations,
            self.state,
            destination_groups=config.destination_groups,
            campaigns=config.campaigns,
            retry_enabled=config.app.delivery_retry_enabled,
            retry_max_attempts=config.app.delivery_retry_max_attempts,
            retry_backoff_seconds=config.app.delivery_retry_backoff_seconds,
            active_deliveries=self._active_deliveries,
            on_delivery_finished=self._wake_delivery_dispatcher,
            on_execution_finished=self._on_pipeline_execution_finished,
        )
        self._outbox_counts: dict[str, int] = {
            "pending": 0,
            "dead_letter": 0,
            "uncertain": 0,
        }
        self.last_shutdown_undelivered: list[InternalEvent] = []
        self._active_http_host: str | None = None
        self._active_http_fallback_token: str = ""
        self.scheduler = RouteScheduler(
            config.routes,
            self.bus,
            self.timers,
            self.pipeline,
            self.registry,
            self.targets,
            self.state,
        )
        self._plugin_instances: list[BridgePlugin] = list(plugins or [])
        self._plugin_factories: list[type[BridgePlugin] | BridgePlugin] = [
            p if hasattr(p, "rpc_call") else type(p) for p in self._plugin_instances
        ]
        self._base_plugin_factories: list[type[BridgePlugin] | BridgePlugin] = list(
            self._plugin_factories
        )
        self._external_plugin_ids: set[str] = set()
        self._base_external_plugin_ids: set[str] = set()
        self._interfaces: list[AccessInterface] = list(interfaces or [])
        self._discover_entrypoints = discover_entrypoints
        self._discover_directory_packs = (
            discover_entrypoints
            if discover_directory_packs is None
            else bool(discover_directory_packs)
        )
        self._started_at: float | None = None
        self._running = False
        self._initialized_resources = False
        self._sources_started = False
        self._interfaces_started = False
        self._runtime_needs_stop = False
        self._reload_skipped_teardown = False
        self._expected_install_pack: tuple[str, Path, str, str] | None = None

    def _on_bus_event_for_stream(self, dumped_event: dict[str, Any]) -> None:
        self.stream_hub.publish(
            "event",
            {
                "event_id": dumped_event.get("event_id", ""),
                "event_type": dumped_event.get("event_type", ""),
                "source_id": dumped_event.get("source_id", ""),
                "target_id": dumped_event.get("target_id"),
                "timestamp": dumped_event.get("timestamp", ""),
                "event": dumped_event,
            },
        )

    def notify_stream_refresh(self, areas: list[str], *, reason: str = "") -> None:
        """Broadcast a lightweight refresh signal to connected Studio SSE clients."""
        self.stream_hub.publish(
            "refresh",
            {
                "areas": list(areas),
                "reason": reason,
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            },
        )

    def _on_pipeline_execution_finished(self, result: ExecutionResult) -> None:
        self.notify_stream_refresh(
            ["status", "history", "deliveries"],
            reason=f"route:{result.route_id}",
        )

    def add_plugin(self, plugin: BridgePlugin, *, external: bool = False) -> None:
        self._plugin_instances.append(plugin)
        factory = plugin if hasattr(plugin, "rpc_call") else type(plugin)
        self._plugin_factories.append(factory)
        self._base_plugin_factories.append(factory)
        if external:
            self._external_plugin_ids.add(plugin.plugin_id)
            self._base_external_plugin_ids.add(plugin.plugin_id)

    def add_interface(self, interface: AccessInterface) -> None:
        self._interfaces.append(interface)

    def set_active_http_listener(
        self, host: str | None, *, fallback_api_token: str = ""
    ) -> None:
        """Record the live HTTP bind host so runtime auth reloads revalidate against it."""
        self._active_http_host = host
        self._active_http_fallback_token = (fallback_api_token or "").strip()

    async def startup(self, *, start_sources: bool = True, start_interfaces: bool = True) -> None:
        if self._running:
            return
        self._initialized_resources = True
        self._sources_started = bool(start_sources)
        self._interfaces_started = bool(start_interfaces)
        try:
            await self.state.initialize()
            self.registry_signer = await resolve_registry_signer(self.state)
            self._host_bus_session = self.session_keys.issue_bus_session("core.cloudevents")
            await self.bus.start()

            # Register configured targets
            self._register_configured_targets()

            # Discover and register Bridge Packs (explicit, entry points, and packs_dir)
            await self._discover_and_load_packs()

            # Discover optional external & drop-in directory plugins
            if self._discover_entrypoints:
                existing_ids = {p.plugin_id for p in self._plugin_instances}
                for cls in discover_entrypoint_plugins():
                    instance = cls()
                    if instance.plugin_id not in existing_ids:
                        self._plugin_instances.append(instance)
                        self._plugin_factories.append(cls)
                        self._base_plugin_factories.append(cls)
                        self._external_plugin_ids.add(instance.plugin_id)
                        self._base_external_plugin_ids.add(instance.plugin_id)
                        existing_ids.add(instance.plugin_id)
                pdir = Path(self.config.app.plugins_dir)
                if self.config_path is not None and not pdir.is_absolute():
                    pdir = self.config_path.parent / pdir
                for entry in discover_directory_plugin_files(pdir):
                    ok_pre, blocked_id, blocked_info, blocked_err = (
                        await self._pre_verify_dropin_plugin_file(entry)
                    )
                    if not ok_pre:
                        rep = AlignmentReport(plugin_id=blocked_id)
                        rep.add_error(blocked_err)
                        self.registry.alignments[blocked_id] = rep
                        self._plugin_trust_status[blocked_id] = blocked_info
                        logger.warning(
                            "Blocked drop-in plugin '%s' before import (%s): %s",
                            blocked_id,
                            blocked_info.get("status", "untrusted"),
                            blocked_err,
                        )
                        continue
                    try:
                        loaded_classes = load_plugin_classes_from_file(
                            entry, module_prefix="edbridge_ext"
                        )
                    except Exception:
                        logger.exception("Failed to load drop-in plugin from '%s'", entry)
                        continue
                    for cls in loaded_classes:
                        instance = cls()
                        if instance.plugin_id not in existing_ids:
                            self._plugin_instances.append(instance)
                            self._plugin_factories.append(cls)
                            self._base_plugin_factories.append(cls)
                            self._external_plugin_ids.add(instance.plugin_id)
                            self._base_external_plugin_ids.add(instance.plugin_id)
                            existing_ids.add(instance.plugin_id)
                ext_dir = (
                    self.config_path.parent / "extensions"
                    if self.config_path is not None
                    else Path("extensions")
                )
                self.extensions.load_directory(ext_dir)

            self._runtime_needs_stop = True
            await self._initialize_and_register_plugins()
            self._sync_ai_skills()

            if start_sources:
                await self._start_aligned_plugins()
                await self.scheduler.start()
                self._start_core_timers()
            self._publish_simulation_snapshot()
            self._runtime_degraded = False
            self._runtime_ready.set()
            await self.refresh_outbox_counts()

            if start_interfaces:
                for iface in self._interfaces:
                    guard = PermissionGuard(
                        f"interface.{iface.interface_id}",
                        [
                            Permission.ROUTE_TRIGGER,
                            Permission.ROUTE_MANAGE,
                            Permission.TIMER_MANAGE_ALL,
                            Permission.TARGET_READ,
                            Permission.EVENT_INGEST,
                        ],
                    )
                    ictx = InterfaceContext(
                        interface_id=iface.interface_id,
                        guard=guard,
                        app=self,
                        timers=ScopedTimers(guard, self.timers),
                        logger=logging.getLogger(f"edbridge.interfaces.{iface.interface_id}"),
                    )
                    await iface.start(ictx)

            self._started_at = time.monotonic()
            self._running = True
            logger.info("ED-Bridge '%s' started (v%s)", self.config.app.name, __version__)
        except BaseException:
            await _run_cleanup_shielded(self._teardown())
            raise

    async def _discover_and_load_packs(self) -> None:
        """Discover, verify, and register Bridge Packs from explicit paths, wheels, and disk."""
        from edbridge.core.pack_catalog import is_core_version_compatible

        candidates: list[
            tuple[Path, Literal["explicit", "entrypoint", "directory"], Path | None]
        ] = [(p, "explicit", None) for p in self._explicit_pack_dirs]
        if self._discover_entrypoints:
            for p in discover_entrypoint_packs():
                candidates.append((p, "entrypoint", None))
        if self._discover_directory_packs:
            packs_dir = self._resolved_packs_dir()
            for p, arc in discover_directory_pack_sources(packs_dir):
                candidates.append((p, "directory", arc))

        if not candidates:
            return

        trusted_keys_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_keys_rows}
        existing_ids = {p.plugin_id for p in self._plugin_instances}
        seen_dirs: set[Path] = set()
        resolved_packs: dict[str, tuple[LoadedPack, PackSignatureBundle | None]] = {}

        # Phase 1: validate and resolve winning pack source per pack_id before
        # instantiating any plugins so PackRegistry and active runtime plugins
        # always come from the exact same archive/directory.
        for pack_dir, source, archive_path in candidates:
            resolved = pack_dir.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            try:
                manifest = load_pack_manifest(resolved)
            except Exception as exc:
                logger.warning("Skipping invalid Bridge Pack at %s: %s", resolved, exc)
                continue

            if not is_core_version_compatible(manifest.pack.min_core_version, __version__):
                logger.warning(
                    "Blocked incompatible Bridge Pack '%s' (v%s): requires Core >= %s "
                    "(running %s)",
                    manifest.pack.pack_id,
                    manifest.pack.version,
                    manifest.pack.min_core_version,
                    __version__,
                )
                continue

            tree_sha = hash_pack_directory(resolved)
            sig_status = "unsigned"
            sig_detail = "No detached bridge-pack.sig.json"
            sig_bundle: PackSignatureBundle | None = None
            sig_file = resolved / PACK_SIGNATURE_FILENAME
            if sig_file.is_file():
                try:
                    bundle = PackSignatureBundle.model_validate_json(
                        sig_file.read_text(encoding="utf-8")
                    )
                    pub_pem = trusted_keys.get(bundle.key_id)
                    if pub_pem:
                        ok_sig, detail = verify_pack_signature(bundle, resolved, pub_pem)
                        sig_status = "publisher_signed" if ok_sig else "tampered"
                        sig_detail = detail
                        if ok_sig:
                            sig_bundle = bundle
                    else:
                        sig_status = "untrusted_key"
                        sig_detail = (
                            f"Signed by unpinned publisher key '{bundle.key_id}' "
                            f"({bundle.publisher})"
                        )
                except Exception as exc:
                    sig_status = "tampered"
                    sig_detail = f"Invalid pack signature: {exc}"

            if sig_status == "tampered":
                logger.warning(
                    "Blocked tampered Bridge Pack '%s': %s", manifest.pack.pack_id, sig_detail
                )
                continue
            if (
                self.config.app.plugin_trust_mode == "strict"
                and source == "directory"
                and sig_status != "publisher_signed"
            ):
                logger.warning(
                    "Blocked unsigned/untrusted directory Bridge Pack '%s' in strict mode: %s",
                    manifest.pack.pack_id,
                    sig_detail,
                )
                continue

            comp_digests: dict[str, dict[str, str]] = {}
            for comp in manifest.data.companions:
                try:
                    _raw, fname, sha = build_companion_archive(resolved, comp)
                    comp_digests[comp.companion_id] = {"filename": fname, "sha256": sha}
                except Exception as exc:
                    logger.warning(
                        "Pack '%s' companion '%s' archive check failed: %s",
                        manifest.pack.pack_id,
                        comp.companion_id,
                        exc,
                    )

            loaded = LoadedPack(
                manifest=manifest,
                root_dir=resolved,
                source=source,
                archive_path=archive_path,
                tree_sha256=tree_sha,
                signature_status=sig_status,
                signature_detail=sig_detail,
                companion_digests=comp_digests,
            )
            prev_entry = resolved_packs.pop(manifest.pack.pack_id, None)
            if prev_entry is not None:
                logger.warning(
                    "Duplicate Bridge Pack '%s' at %s (v%s) overrides earlier source %s (v%s)",
                    manifest.pack.pack_id,
                    archive_path or resolved,
                    manifest.pack.version,
                    prev_entry[0].archive_path or prev_entry[0].root_dir,
                    prev_entry[0].manifest.pack.version,
                )
            resolved_packs[manifest.pack.pack_id] = (loaded, sig_bundle)

        # Verify pending pack install target BEFORE loading or instantiating any plugins
        # so a shadowed duplicate archive can never execute before rollback.
        expected_install = getattr(self, "_expected_install_pack", None)
        if expected_install is not None:
            exp_pid, exp_arc, exp_ver, exp_sha = expected_install
            resolved_entry = resolved_packs.get(exp_pid)
            if resolved_entry is None:
                raise RuntimeError(
                    f"Pack '{exp_pid}' did not activate after reload; rolled back"
                )
            resolved_pack = resolved_entry[0]
            if exp_ver and resolved_pack.manifest.pack.version != exp_ver:
                raise RuntimeError(
                    f"Pack '{exp_pid}' expected version '{exp_ver}' but active "
                    f"version is '{resolved_pack.manifest.pack.version}'; rolled back"
                )
            if (
                resolved_pack.source != "directory"
                or resolved_pack.archive_path is None
                or resolved_pack.archive_path.resolve() != exp_arc
            ):
                raise RuntimeError(
                    f"Pack '{exp_pid}' did not activate from installed archive "
                    f"'{exp_arc.name}' (active source: "
                    f"{resolved_pack.archive_path or resolved_pack.root_dir}); rolled back"
                )
            if exp_sha and resolved_pack.tree_sha256 != exp_sha:
                raise RuntimeError(
                    f"Pack '{exp_pid}' active content hash did not match installed archive; "
                    "rolled back"
                )

        # Phase 2: register resolved packs and load their plugins
        for loaded, sig_bundle in resolved_packs.values():
            manifest = loaded.manifest
            resolved = loaded.root_dir
            source = loaded.source
            sig_status = loaded.signature_status
            sig_detail = loaded.signature_detail
            self.packs.register(loaded)

            for cls in load_pack_plugin_classes(loaded):
                try:
                    instance = cls()
                except Exception as exc:
                    logger.warning(
                        "Failed instantiating plugin '%s' from pack '%s': %s",
                        getattr(cls, "__name__", cls),
                        manifest.pack.pack_id,
                        exc,
                    )
                    continue
                if instance.plugin_id not in existing_ids:
                    self._plugin_instances.append(instance)
                    self._plugin_factories.append(cls)
                    if source == "directory":
                        self._external_plugin_ids.add(instance.plugin_id)
                    if sig_status == "publisher_signed" and sig_bundle is not None:
                        src_file = inspect.getsourcefile(cls)
                        in_pack_tree = bool(
                            src_file and Path(src_file).resolve().is_relative_to(resolved)
                        )
                        if in_pack_tree:
                            self._pack_verified_plugins[instance.plugin_id] = {
                                "status": "publisher_signed",
                                "detail": (
                                    f"Verified via Bridge Pack '{manifest.pack.pack_id}' "
                                    f"({sig_detail})"
                                ),
                                "publisher": sig_bundle.publisher,
                                "key_id": sig_bundle.key_id,
                                "signed_at": sig_bundle.signed_at,
                                "pack_id": manifest.pack.pack_id,
                            }
                    existing_ids.add(instance.plugin_id)

    def _sync_ai_skills(self) -> None:
        """Refresh the AI Skills Library from authorized Bridge Packs and active plugins."""
        self.ai.skills.clear_external()
        trust_mode = self.config.ai.skill_trust_mode
        active_plugins = set(self.registry.plugins.keys())

        # 1. Bridge Pack skills (under <pack_root>/server/skills/)
        for lp in sorted(self.packs.packs.values(), key=lambda x: x.manifest.pack.pack_id):
            pack_id = lp.manifest.pack.pack_id
            skills_root = (lp.root_dir / "server" / "skills").resolve()
            for sk in lp.manifest.server.skills:
                if sk.required_plugin and sk.required_plugin not in active_plugins:
                    continue
                spath = _safe_rel_path(lp.root_dir, sk.file)
                if spath is None or not spath.is_file():
                    logger.warning("Pack '%s' skill file '%s' not found", pack_id, sk.file)
                    continue
                try:
                    spath.relative_to(skills_root)
                except ValueError:
                    logger.warning(
                        "Pack '%s' skill '%s' escapes server/skills/: %s",
                        pack_id,
                        sk.skill_id,
                        sk.file,
                    )
                    continue
                try:
                    raw_md = spath.read_text(encoding="utf-8")
                except Exception as exc:
                    logger.warning("Failed reading pack skill '%s': %s", spath, exc)
                    continue
                self.ai.skills.register_external_skill(
                    source_kind="pack",
                    source_id=pack_id,
                    trust_status=lp.signature_status,
                    raw_markdown=raw_md,
                    local_skill_id=sk.skill_id,
                    fallback_description=sk.description,
                    source_path=str(spath),
                    pack_source=lp.source,
                    skill_trust_mode=trust_mode,
                )

        # 2. Plugin manifest skills (file inside plugin package dir or inline content)
        for pid, plugin in sorted(self.registry.plugins.items()):
            manifest = plugin.get_manifest()
            if not manifest.skills:
                continue
            trust_status = str(
                (self._plugin_trust_status.get(pid) or {}).get("status", "unsigned")
            )
            src_file = inspect.getsourcefile(type(plugin))
            pkg_root = Path(src_file).resolve().parent if src_file else None
            for sk in manifest.skills:
                raw_md = ""
                source_path = ""
                if sk.file:
                    if pkg_root is None:
                        logger.warning(
                            "Plugin '%s' skill '%s' specifies file but source dir is unknown",
                            pid,
                            sk.skill_id,
                        )
                        continue
                    spath = _safe_rel_path(pkg_root, sk.file)
                    if spath is None or not spath.is_file():
                        logger.warning(
                            "Plugin '%s' skill file '%s' not found", pid, sk.file
                        )
                        continue
                    raw_md = spath.read_text(encoding="utf-8")
                    source_path = str(spath)
                elif sk.content.strip():
                    raw_md = sk.content
                else:
                    continue
                self.ai.skills.register_external_skill(
                    source_kind="plugin",
                    source_id=pid,
                    trust_status=trust_status,
                    raw_markdown=raw_md,
                    local_skill_id=sk.skill_id,
                    fallback_name=sk.name,
                    fallback_description=sk.description,
                    fallback_tags=sk.tags,
                    fallback_min_role=sk.min_role,
                    source_path=source_path,
                    skill_trust_mode=trust_mode,
                )

    def _resolved_packs_dir(self) -> Path:
        packs_dir = Path(self.config.app.packs_dir)
        if self.config_path is not None and not packs_dir.is_absolute():
            packs_dir = self.config_path.parent / packs_dir
        return packs_dir.resolve()

    @staticmethod
    def _is_owned_rollback_archive_name(pack_id: str, filename: str) -> bool:
        """Return True only when ``filename`` is a valid rollback archive owned by ``pack_id``."""
        if not filename or "/" in filename or "\\" in filename:
            return False
        if filename == f"{pack_id}.ebpack":
            return True
        if re.fullmatch(rf"{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack", filename):
            return True
        return bool(re.fullmatch(rf"{re.escape(pack_id)}-[0-9a-f]{{16}}\.ebpack", filename))

    def _pack_rollback_paths(self, pack_id: str) -> tuple[Path, Path] | None:
        from edbridge.core.pack_catalog import is_valid_pack_id

        pid = (pack_id or "").strip()
        if not is_valid_pack_id(pid):
            return None
        packs_dir = self._resolved_packs_dir()
        arc = _safe_rel_path(packs_dir, f".rollback/{pid}.ebpack")
        meta = _safe_rel_path(packs_dir, f".rollback/{pid}.json")
        if arc is None or meta is None:
            return None
        return arc, meta

    def _load_verified_rollback_snapshot(
        self, pack_id: str
    ) -> tuple[dict[str, Any], bytes] | None:
        """Load and SHA-256-verify the active rollback snapshot pair for ``pack_id``."""
        paths = self._pack_rollback_paths(pack_id)
        if paths is None:
            return None
        legacy_arc_path, meta_path = paths
        rb_dir = meta_path.parent
        if rb_dir.is_symlink() or not meta_path.is_file() or meta_path.is_symlink():
            return None
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(parsed, dict):
            return None
        if str(parsed.get("pack_id") or "").strip() != pack_id.strip():
            return None
        expected_sha = str(parsed.get("archive_sha256") or "").strip().lower()
        if len(expected_sha) != 64 or any(c not in "0123456789abcdef" for c in expected_sha):
            return None
        archive_file = str(parsed.get("archive_file") or "").strip()
        if archive_file:
            if not self._is_owned_rollback_archive_name(pack_id, archive_file):
                return None
            arc_path = _safe_rel_path(rb_dir, archive_file)
        else:
            arc_path = legacy_arc_path
        if arc_path is None or not arc_path.is_file() or arc_path.is_symlink():
            return None
        try:
            if arc_path.stat().st_size > MAX_EBPACK_BYTES:
                return None
            raw = arc_path.read_bytes()
        except OSError:
            return None
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            logger.warning(
                "Ignoring corrupted/mismatched rollback snapshot for pack '%s' "
                "(expected sha256=%s, actual=%s)",
                pack_id,
                expected_sha[:16],
                actual_sha[:16],
            )
            return None
        info: dict[str, Any] = {
            "pack_id": pack_id,
            "version": str(parsed.get("version") or ""),
            "saved_at": str(parsed.get("saved_at") or ""),
            "archive_file": arc_path.name,
            "archive_sha256": actual_sha,
            "replaced_by_version": str(parsed.get("replaced_by_version") or ""),
        }
        return info, raw

    def get_pack_rollback_info(self, pack_id: str) -> dict[str, Any] | None:
        """Return verified rollback snapshot metadata for a directory pack, if available."""
        loaded = self._load_verified_rollback_snapshot(pack_id)
        if loaded is None:
            return None
        return loaded[0]

    def serialize_packs_catalog(self) -> list[dict[str, Any]]:
        """Serialize loaded packs enriched with runtime rollback snapshot availability."""
        items = self.packs.serialize_catalog()
        for item in items:
            pid = str(item.get("pack_id") or "")
            rb = self.get_pack_rollback_info(pid) if item.get("source") == "directory" else None
            item["rollback_available"] = rb is not None
            item["rollback_version"] = rb.get("version") or None if rb else None
            item["rollback_saved_at"] = rb.get("saved_at") or None if rb else None
        return items

    def _save_pack_rollback_snapshot(
        self,
        pack_id: str,
        prev_archive_bytes: bytes,
        *,
        previous_version: str,
        replaced_by_version: str,
    ) -> dict[str, Any] | None:
        paths = self._pack_rollback_paths(pack_id)
        if paths is None or not prev_archive_bytes:
            return None
        if len(prev_archive_bytes) > MAX_EBPACK_BYTES:
            raise ValueError(
                f"Previous pack archive exceeds maximum size ({MAX_EBPACK_BYTES} bytes)"
            )
        legacy_arc_path, meta_path = paths
        rb_dir = meta_path.parent
        if rb_dir.is_symlink():
            raise ValueError("Refusing to write pack rollback into symlinked directory")
        rb_dir.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(prev_archive_bytes).hexdigest()
        saved_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        # Use '@' separator (disallowed in valid pack_ids) so generation archives
        # can never collide with legacy '<sibling_pack_id>.ebpack' files.
        archive_file = f"{pack_id}@{sha[:16]}.ebpack"
        gen_arc_path = _safe_rel_path(rb_dir, archive_file)
        if gen_arc_path is None:
            raise ValueError(f"Invalid rollback archive filename '{archive_file}'")

        # Check whether the currently committed metadata already references this content hash
        prev_referenced_file = ""
        if meta_path.is_file() and not meta_path.is_symlink():
            with contextlib.suppress(Exception):
                old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(old_meta, dict):
                    prev_referenced_file = str(old_meta.get("archive_file") or "")

        tmp_arc: Path | None = None
        tmp_meta: Path | None = None
        created_new_gen = False
        meta_committed = False
        try:
            need_write_gen = True
            if gen_arc_path.is_file() and not gen_arc_path.is_symlink():
                with contextlib.suppress(OSError):
                    if (
                        gen_arc_path.stat().st_size == len(prev_archive_bytes)
                        and hashlib.sha256(gen_arc_path.read_bytes()).hexdigest() == sha
                    ):
                        need_write_gen = False
            if need_write_gen:
                if gen_arc_path.is_symlink():
                    raise ValueError(
                        f"Refusing to overwrite symlinked rollback archive '{gen_arc_path.name}'"
                    )
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=rb_dir, prefix=f".{pack_id}-rb-", suffix=".tmp", delete=False
                ) as fh:
                    fh.write(prev_archive_bytes)
                    tmp_arc = Path(fh.name)
                tmp_arc.replace(gen_arc_path)
                tmp_arc = None
                created_new_gen = True
            meta = {
                "pack_id": pack_id,
                "version": previous_version,
                "saved_at": saved_at,
                "archive_file": archive_file,
                "archive_sha256": sha,
                "replaced_by_version": replaced_by_version,
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=rb_dir,
                prefix=f".{pack_id}-rbmeta-",
                suffix=".tmp",
                delete=False,
            ) as fh:
                json.dump(meta, fh, indent=2)
                tmp_meta = Path(fh.name)
            tmp_meta.replace(meta_path)
            tmp_meta = None
            meta_committed = True

            # Best-effort prune superseded generation archives belonging strictly to pack_id
            gen_pattern = re.compile(rf"^{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack$")
            with contextlib.suppress(OSError):
                for cand in rb_dir.iterdir():
                    if (
                        cand.name != archive_file
                        and gen_pattern.match(cand.name)
                        and cand.is_file()
                        and not cand.is_symlink()
                    ):
                        with contextlib.suppress(OSError):
                            cand.unlink(missing_ok=True)
            if (
                prev_referenced_file
                and prev_referenced_file != archive_file
                and self._is_owned_rollback_archive_name(pack_id, prev_referenced_file)
            ):
                prev_cand = _safe_rel_path(rb_dir, prev_referenced_file)
                if prev_cand is not None and prev_cand.is_file() and not prev_cand.is_symlink():
                    sibling_meta = _safe_rel_path(rb_dir, f"{prev_cand.stem}.json")
                    if sibling_meta is None or not sibling_meta.exists():
                        with contextlib.suppress(OSError):
                            prev_cand.unlink(missing_ok=True)
            if legacy_arc_path.is_file() and not legacy_arc_path.is_symlink():
                with contextlib.suppress(OSError):
                    legacy_arc_path.unlink(missing_ok=True)
            return meta
        finally:
            if tmp_arc is not None and tmp_arc.exists():
                tmp_arc.unlink(missing_ok=True)
            if tmp_meta is not None and tmp_meta.exists():
                tmp_meta.unlink(missing_ok=True)
            if not meta_committed and created_new_gen and prev_referenced_file != archive_file:
                with contextlib.suppress(OSError):
                    gen_arc_path.unlink(missing_ok=True)

    async def inspect_ebpack(self, archive_bytes: bytes) -> dict[str, Any]:
        """Inspect and cryptographically verify an uploaded .ebpack archive before install."""
        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        strict = self.config.app.plugin_trust_mode == "strict"
        report = inspect_ebpack_bytes(
            archive_bytes,
            trusted_keys=trusted_keys,
            strict=strict,
            core_version=__version__,
        )
        pid = str(report.get("pack_id") or "")
        existing = self.packs.get(pid) if pid else None
        report["already_installed"] = existing is not None
        report["installed_source"] = existing.source if existing is not None else None
        report["trust_mode"] = self.config.app.plugin_trust_mode
        return report

    async def install_ebpack(
        self,
        archive_bytes: bytes,
        *,
        overwrite: bool = True,
        expected_pack_id: str = "",
    ) -> dict[str, Any]:
        """Verify, install a .ebpack archive into packs_dir, and hot-reload BridgeApp."""
        report = await self.inspect_ebpack(archive_bytes)
        if not report.get("ok"):
            errs = "; ".join(report.get("errors") or ["Pack verification failed"])
            raise ValueError(errs)
        pack_id = str(report.get("pack_id") or "").strip()
        if not pack_id:
            raise ValueError("Pack manifest missing pack_id")
        want_id = expected_pack_id.strip()
        if want_id and pack_id != want_id:
            raise ValueError(
                f"Pack ID mismatch: expected '{want_id}', but archive contains '{pack_id}'"
            )

        async with self._reload_lock:
            return await self._install_ebpack_unlocked(
                archive_bytes,
                pack_id=pack_id,
                report=report,
                overwrite=overwrite,
            )

    async def _install_ebpack_unlocked(
        self,
        archive_bytes: bytes,
        *,
        pack_id: str,
        report: dict[str, Any],
        overwrite: bool = True,
    ) -> dict[str, Any]:
        """Install verified ``.ebpack`` bytes while ``self._reload_lock`` is held."""
        existing = self.packs.get(pack_id)
        if existing is not None and existing.source == "entrypoint":
            raise ValueError(
                f"Pack '{pack_id}' is installed via a Python wheel entry point; "
                "manage it with pip instead of uploading an archive"
            )
        if existing is not None and not overwrite:
            raise FileExistsError(f"Pack '{pack_id}' is already installed")

        packs_dir = self._resolved_packs_dir()
        packs_dir.mkdir(parents=True, exist_ok=True)
        dest_arc = _safe_rel_path(packs_dir, f"{pack_id}.ebpack")
        if dest_arc is None:
            raise ValueError(f"Invalid pack_id '{pack_id}'")
        extracted_dir = _safe_rel_path(packs_dir, f".extracted/{pack_id}")
        legacy_dir = _safe_rel_path(packs_dir, pack_id)
        if legacy_dir is not None and legacy_dir.is_symlink():
            raise ValueError(
                f"Refusing to replace symlinked pack directory '{legacy_dir.name}'"
            )
        if not overwrite and (
            dest_arc.exists() or (legacy_dir is not None and legacy_dir.exists())
        ):
            raise FileExistsError(
                f"Pack '{pack_id}' already exists on disk (use overwrite=True to replace)"
            )
        expected_version = str(report.get("version") or "").strip()
        expected_tree_sha = str(report.get("tree_sha256") or "").strip()

        # Resolve any noncanonical source archive or unpacked directory for the loaded pack
        prev_noncanonical_arc: Path | None = None
        prev_noncanonical_extracted: Path | None = None
        prev_noncanonical_dir: Path | None = None
        extracted_root = (packs_dir / ".extracted").resolve()
        if existing is not None and existing.source == "directory":
            if (
                existing.archive_path is not None
                and not existing.archive_path.is_symlink()
                and existing.archive_path.is_file()
                and existing.archive_path.resolve().is_relative_to(packs_dir)
                and existing.archive_path.resolve() != dest_arc.resolve()
            ):
                prev_noncanonical_arc = existing.archive_path.resolve()
                cand_ext = _safe_rel_path(
                    packs_dir, f".extracted/{prev_noncanonical_arc.stem}"
                )
                if cand_ext is not None and cand_ext.exists():
                    prev_noncanonical_extracted = cand_ext
            elif (
                existing.archive_path is None
                and not existing.root_dir.is_symlink()
                and existing.root_dir.is_dir()
                and existing.root_dir.resolve().is_relative_to(packs_dir)
                and not existing.root_dir.resolve().is_relative_to(extracted_root)
                and (legacy_dir is None or existing.root_dir.resolve() != legacy_dir.resolve())
            ):
                prev_noncanonical_dir = existing.root_dir.resolve()

        backup_dir = Path(tempfile.mkdtemp(prefix=f".{pack_id}-bak-", dir=packs_dir))
        had_prev_arc = dest_arc.exists()
        had_prev_extracted = bool(extracted_dir is not None and extracted_dir.exists())
        had_prev_legacy_dir = bool(
            legacy_dir is not None and legacy_dir.is_dir() and not legacy_dir.is_symlink()
        )
        prev_discover = self._discover_directory_packs
        prev_version = existing.manifest.pack.version if existing is not None else ""
        prev_rollback_bytes: bytes | None = None
        if had_prev_arc:
            shutil.copy2(dest_arc, backup_dir / "prev.ebpack")
        if prev_noncanonical_arc is not None:
            shutil.copy2(prev_noncanonical_arc, backup_dir / "prev_noncanonical.ebpack")
        if prev_noncanonical_extracted is not None:
            shutil.copytree(prev_noncanonical_extracted, backup_dir / "prev_noncanonical_ext")
        if had_prev_extracted and extracted_dir is not None:
            shutil.copytree(extracted_dir, backup_dir / "prev_extracted")
        if had_prev_legacy_dir and legacy_dir is not None:
            shutil.copytree(legacy_dir, backup_dir / "prev_legacy_dir")
        if prev_noncanonical_dir is not None:
            shutil.copytree(prev_noncanonical_dir, backup_dir / "prev_noncanonical_dir")

        # Select rollback snapshot bytes strictly from the active loaded pack source
        if existing is not None and existing.source == "directory":
            if prev_noncanonical_arc is not None:
                prev_rollback_bytes = (backup_dir / "prev_noncanonical.ebpack").read_bytes()
            elif (
                existing.archive_path is not None
                and had_prev_arc
                and existing.archive_path.resolve() == dest_arc.resolve()
            ):
                prev_rollback_bytes = (backup_dir / "prev.ebpack").read_bytes()
            elif prev_noncanonical_dir is not None:
                with contextlib.suppress(Exception):
                    arc_out, _ = build_pack_archive(
                        backup_dir / "prev_noncanonical_dir",
                        backup_dir / "prev_noncanonical_dir.ebpack",
                    )
                    prev_rollback_bytes = arc_out.read_bytes()
            elif had_prev_legacy_dir:
                with contextlib.suppress(Exception):
                    arc_out, _ = build_pack_archive(
                        backup_dir / "prev_legacy_dir",
                        backup_dir / "prev_legacy.ebpack",
                    )
                    prev_rollback_bytes = arc_out.read_bytes()
            elif had_prev_arc:
                prev_rollback_bytes = (backup_dir / "prev.ebpack").read_bytes()

        def _restore_pack_backup() -> None:
            if had_prev_arc:
                bak_arc = backup_dir / "prev.ebpack"
                if bak_arc.exists():
                    tmp_restore = dest_arc.with_suffix(".ebpack.restore")
                    shutil.copy2(bak_arc, tmp_restore)
                    tmp_restore.replace(dest_arc)
            elif dest_arc.exists():
                dest_arc.unlink(missing_ok=True)
            if prev_noncanonical_arc is not None:
                bak_nc = backup_dir / "prev_noncanonical.ebpack"
                if bak_nc.exists():
                    tmp_nc = prev_noncanonical_arc.with_suffix(".ebpack.restore")
                    shutil.copy2(bak_nc, tmp_nc)
                    tmp_nc.replace(prev_noncanonical_arc)
            if prev_noncanonical_extracted is not None:
                if prev_noncanonical_extracted.exists():
                    shutil.rmtree(prev_noncanonical_extracted, ignore_errors=True)
                bak_nc_ext = backup_dir / "prev_noncanonical_ext"
                if bak_nc_ext.exists():
                    prev_noncanonical_extracted.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(bak_nc_ext, prev_noncanonical_extracted)
            if extracted_dir is not None:
                if extracted_dir.exists():
                    shutil.rmtree(extracted_dir, ignore_errors=True)
                if had_prev_extracted and (backup_dir / "prev_extracted").exists():
                    extracted_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(backup_dir / "prev_extracted", extracted_dir)
            if legacy_dir is not None:
                if legacy_dir.exists():
                    shutil.rmtree(legacy_dir, ignore_errors=True)
                if had_prev_legacy_dir and (backup_dir / "prev_legacy_dir").exists():
                    shutil.copytree(backup_dir / "prev_legacy_dir", legacy_dir)
            if prev_noncanonical_dir is not None:
                if prev_noncanonical_dir.exists():
                    shutil.rmtree(prev_noncanonical_dir, ignore_errors=True)
                bak_nc_dir = backup_dir / "prev_noncanonical_dir"
                if bak_nc_dir.exists():
                    shutil.copytree(bak_nc_dir, prev_noncanonical_dir)
            self._discover_directory_packs = prev_discover

        tmp_path: Path | None = None
        install_succeeded = False
        rollback_succeeded = False
        try:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=packs_dir,
                    prefix=f".{pack_id}-",
                    suffix=".ebpack.tmp",
                    delete=False,
                ) as fh:
                    fh.write(archive_bytes)
                    tmp_path = Path(fh.name)
                tmp_path.replace(dest_arc)
                tmp_path = None
            finally:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

            if had_prev_legacy_dir and legacy_dir is not None and legacy_dir.is_dir():
                shutil.rmtree(legacy_dir)
            if prev_noncanonical_arc is not None and prev_noncanonical_arc.exists():
                prev_noncanonical_arc.unlink(missing_ok=True)
            if prev_noncanonical_extracted is not None and prev_noncanonical_extracted.exists():
                shutil.rmtree(prev_noncanonical_extracted, ignore_errors=True)
            if prev_noncanonical_dir is not None and prev_noncanonical_dir.is_dir():
                shutil.rmtree(prev_noncanonical_dir)

            from edbridge.core.registry import _PACK_SOURCE_FINDER

            _PACK_SOURCE_FINDER.unregister_prefix(f"edbridge_pack_{pack_id}")
            self._discover_directory_packs = True
            self._suppress_reload_stream_refresh = True
            self._expected_install_pack = (
                pack_id,
                dest_arc.resolve(),
                expected_version,
                expected_tree_sha,
            )
            try:
                await self._reload_unlocked(self.config)
            finally:
                self._expected_install_pack = None
                self._suppress_reload_stream_refresh = False
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise RuntimeError(
                    f"Pack '{pack_id}' did not activate after reload; rolled back"
                )
            if expected_version and loaded.manifest.pack.version != expected_version:
                raise RuntimeError(
                    f"Pack '{pack_id}' expected version '{expected_version}' but active "
                    f"version is '{loaded.manifest.pack.version}'; rolled back"
                )
            if (
                loaded.source != "directory"
                or loaded.archive_path is None
                or loaded.archive_path.resolve() != dest_arc.resolve()
            ):
                raise RuntimeError(
                    f"Pack '{pack_id}' did not activate from installed archive "
                    f"'{dest_arc.name}' (active source: "
                    f"{loaded.archive_path or loaded.root_dir}); rolled back"
                )
            if expected_tree_sha and loaded.tree_sha256 != expected_tree_sha:
                raise RuntimeError(
                    f"Pack '{pack_id}' active content hash did not match installed archive; "
                    "rolled back"
                )
            rollback_meta: dict[str, Any] | None = None
            rollback_warning: str | None = None
            if (
                existing is not None
                and existing.source == "directory"
                and prev_rollback_bytes is not None
                and prev_rollback_bytes != archive_bytes
            ):
                try:
                    rollback_meta = self._save_pack_rollback_snapshot(
                        pack_id,
                        prev_rollback_bytes,
                        previous_version=prev_version,
                        replaced_by_version=loaded.manifest.pack.version,
                    )
                except Exception as rb_exc:
                    rollback_warning = f"Failed saving rollback snapshot: {rb_exc}"
                    logger.warning(
                        "Installed pack '%s' v%s, but failed saving rollback snapshot for v%s: %s",
                        pack_id,
                        loaded.manifest.pack.version,
                        prev_version,
                        rb_exc,
                    )
            self.notify_stream_refresh(
                ["status", "routes", "timers", "deliveries", "packs"], reason="reload"
            )
            install_succeeded = True
            return {
                "ok": True,
                "pack_id": pack_id,
                "version": loaded.manifest.pack.version,
                "signature_status": loaded.signature_status,
                "archive_path": str(dest_arc),
                "rollback_saved": rollback_meta is not None,
                "rollback_version": (rollback_meta or {}).get("version") or None,
                "rollback_warning": rollback_warning,
                "report": report,
            }
        except BaseException:

            async def _rollback_pack() -> None:
                nonlocal rollback_succeeded
                _restore_pack_backup()
                await self._reload_unlocked(self.config)
                rollback_succeeded = True

            try:
                await _run_cleanup_shielded(_rollback_pack())
            except BaseException:
                logger.exception(
                    "Failed rolling back pack '%s' installation; preserving backup at '%s'",
                    pack_id,
                    backup_dir,
                )
            raise
        finally:
            if install_succeeded or rollback_succeeded:
                shutil.rmtree(backup_dir, ignore_errors=True)

    async def is_packs_onboarding_dismissed(self) -> bool:
        """Return True if an admin has dismissed the first-run Pack Store onboarding flow."""
        val = await self.state.get_state("core.studio", "packs_onboarding_dismissed")
        return bool(val)

    async def set_packs_onboarding_dismissed(self, dismissed: bool = True) -> None:
        """Persist the first-run Pack Store onboarding dismissal state."""
        await self.state.set_state("core.studio", "packs_onboarding_dismissed", bool(dismissed))

    async def packs_onboarding_needed(self) -> bool:
        """Return True when 0 Bridge Packs are installed and onboarding has not been dismissed."""
        if self.packs.packs:
            return False
        return not await self.is_packs_onboarding_dismissed()

    async def fetch_pack_catalog(
        self,
        catalog_url: str,
        *,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Fetch a remote static ``pack-index.json`` catalog under outbound SSRF policy."""
        from edbridge.core.pack_catalog import (
            fetch_pack_catalog as _fetch_catalog,
        )
        from edbridge.core.pack_catalog import (
            is_core_version_compatible,
            is_newer_version,
        )

        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        result = await _fetch_catalog(
            catalog_url,
            policy=self.config.effective_network_policy(),
            trusted_keys=trusted_keys,
            session=session,
        )
        for item in result.get("packs", []):
            existing = self.packs.get(str(item.get("pack_id") or ""))
            installed_ver = existing.manifest.pack.version if existing is not None else None
            min_core = str(item.get("min_core_version") or "0.1.0").strip() or "0.1.0"
            core_compat = is_core_version_compatible(min_core, __version__)
            item["already_installed"] = existing is not None
            item["installed_version"] = installed_ver
            item["installed_source"] = existing.source if existing is not None else None
            item["core_version"] = __version__
            item["core_compatible"] = core_compat
            item["core_compatibility_error"] = (
                ""
                if core_compat
                else f"Requires Core >= {min_core} (running {__version__})"
            )
            item["update_available"] = bool(
                installed_ver and is_newer_version(str(item.get("version") or ""), installed_ver)
            )
        result["core_version"] = __version__
        result["trust_mode"] = self.config.app.plugin_trust_mode
        return result

    async def install_pack_by_id(
        self,
        pack_id: str,
        *,
        catalog_urls: list[str] | None = None,
        overwrite: bool = True,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Resolve ``pack_id`` in configured catalogs, verify, install, and hot-reload."""
        from edbridge.core.pack_catalog import resolve_pack_in_catalogs

        urls = list(catalog_urls) if catalog_urls is not None else list(
            self.config.app.pack_catalog_urls
        )
        trusted_rows = await self.state.list_trusted_publishers()
        trusted_keys = {k["key_id"]: k["public_key_pem"] for k in trusted_rows}
        resolved = await resolve_pack_in_catalogs(
            pack_id,
            urls,
            policy=self.config.effective_network_policy(),
            trusted_keys=trusted_keys,
            session=session,
        )
        entry = resolved["entry"]
        result = await self.install_ebpack_url(
            str(entry["download_url"]),
            expected_sha256=str(entry.get("sha256") or ""),
            expected_pack_id=pack_id.strip(),
            overwrite=overwrite,
            session=session,
        )
        result["catalog_url"] = resolved["catalog_url"]
        result["catalog_signature_status"] = resolved["signature_status"]
        return result

    async def check_pack_updates(
        self,
        *,
        catalog_urls: list[str] | None = None,
        session: Any | None = None,
        _persist: bool = True,
    ) -> dict[str, Any]:
        """Check configured signed catalogs for newer versions of installed Bridge Packs."""
        from edbridge.core.pack_catalog import (
            is_core_version_compatible,
            is_newer_version,
            parse_semver_tuple,
        )

        urls = [
            u.strip()
            for u in (
                catalog_urls if catalog_urls is not None else self.config.app.pack_catalog_urls
            )
            if u and u.strip()
        ]
        warnings: list[str] = []
        best_by_pack: dict[str, tuple[int, Any, dict[str, Any]]] = {}

        for url in urls:
            try:
                cat = await self.fetch_pack_catalog(url, session=session)
            except Exception as exc:
                warnings.append(f"{url}: {exc}")
                continue
            sig_status = str(cat.get("signature_status") or "unsigned")
            if sig_status == "tampered":
                warnings.append(f"{url}: skipped tampered catalog")
                continue
            trust_rank = 1 if sig_status == "publisher_signed" else 0
            for item in cat.get("packs", []):
                pid = str(item.get("pack_id") or "").strip()
                if not pid:
                    continue
                ver_tuple = parse_semver_tuple(str(item.get("version") or ""))
                cand_record = {
                    **item,
                    "catalog_url": url,
                    "catalog_signature_status": sig_status,
                }
                prev = best_by_pack.get(pid)
                if prev is None or (trust_rank, ver_tuple) > (prev[0], prev[1]):
                    best_by_pack[pid] = (trust_rank, ver_tuple, cand_record)

        updates: list[dict[str, Any]] = []
        for pid, lp in sorted(self.packs.packs.items()):
            installed_ver = lp.manifest.pack.version
            found = best_by_pack.get(pid)
            if found is None:
                min_core_installed = (
                    str(lp.manifest.pack.min_core_version or "0.1.0").strip() or "0.1.0"
                )
                updates.append(
                    {
                        "pack_id": pid,
                        "name": lp.manifest.pack.name,
                        "installed_version": installed_ver,
                        "latest_version": None,
                        "min_core_version": min_core_installed,
                        "core_compatible": is_core_version_compatible(
                            min_core_installed, __version__
                        ),
                        "update_available": False,
                        "source": lp.source,
                        "can_auto_update": False,
                        "download_url": "",
                        "sha256": "",
                        "catalog_url": "",
                        "catalog_signature_status": "",
                        "publisher_trusted": False,
                    }
                )
                continue
            cand = found[2]
            latest_ver = str(cand.get("version") or "")
            min_core = str(cand.get("min_core_version") or "0.1.0").strip() or "0.1.0"
            core_compat = is_core_version_compatible(min_core, __version__)
            has_update = is_newer_version(latest_ver, installed_ver)
            updates.append(
                {
                    "pack_id": pid,
                    "name": lp.manifest.pack.name,
                    "installed_version": installed_ver,
                    "latest_version": latest_ver,
                    "min_core_version": min_core,
                    "core_compatible": core_compat,
                    "update_available": has_update,
                    "source": lp.source,
                    "can_auto_update": bool(
                        has_update and lp.source == "directory" and core_compat
                    ),
                    "download_url": str(cand.get("download_url") or ""),
                    "sha256": str(cand.get("sha256") or ""),
                    "catalog_url": str(cand.get("catalog_url") or ""),
                    "catalog_signature_status": str(cand.get("catalog_signature_status") or ""),
                    "publisher_trusted": bool(cand.get("publisher_trusted")),
                }
            )

        if _persist:
            existing = await self._load_cached_update_snapshot()
            merged = dict(existing or {})
            merged["last_checked_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            merged["source"] = "manual"
            merged["packs"] = updates
            merged["warnings"] = warnings
            await self._save_cached_update_snapshot(merged)

        return {
            "ok": True,
            "checked_catalogs": urls,
            "warnings": warnings,
            "updates": updates,
            "updates_available": sum(1 for u in updates if u["update_available"]),
        }

    async def _load_cached_update_snapshot(self) -> dict[str, Any] | None:
        if self._cached_update_status is not None:
            return self._cached_update_status
        stored = await self.state.get_state("core.updates", "last_check")
        if isinstance(stored, dict):
            self._cached_update_status = stored
            return stored
        return None

    async def _save_cached_update_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._cached_update_status = snapshot
        with contextlib.suppress(Exception):
            await self.state.set_state("core.updates", "last_check", snapshot)

    async def get_update_status(self) -> dict[str, Any]:
        """Return cached Core + Bridge Pack update status reconciled with live versions."""
        from edbridge.core.updates import reconcile_update_snapshot

        cached = await self._load_cached_update_snapshot()
        return reconcile_update_snapshot(
            cached,
            current_version=__version__,
            installed_packs=self.packs.packs,
            enabled=self.config.app.update_check_enabled,
            interval_hours=self.config.app.update_check_interval_hours,
            core_release_check_url=self.config.app.core_release_check_url,
            pack_catalog_urls=list(self.config.app.pack_catalog_urls),
        )

    async def check_all_updates(
        self,
        *,
        catalog_urls: list[str] | None = None,
        core_url: str | None = None,
        session: Any | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        """Check both Core release metadata and configured Pack catalogs for updates."""
        from edbridge.core.updates import fetch_latest_core_release, reconcile_update_snapshot

        async with self._update_check_lock:
            warnings: list[str] = []
            target_core_url = (
                core_url if core_url is not None else self.config.app.core_release_check_url
            ).strip()
            core_info: dict[str, Any] = {
                "current_version": __version__,
                "latest_version": None,
                "tag_name": "",
                "update_available": False,
                "release_url": "",
                "release_name": "",
                "published_at": "",
                "checked_url": target_core_url,
                "error": None,
            }
            if target_core_url:
                try:
                    core_info = await fetch_latest_core_release(
                        target_core_url,
                        current_version=__version__,
                        policy=self.config.effective_network_policy(),
                        session=session,
                    )
                except Exception as exc:
                    err_msg = str(exc)
                    core_info["error"] = err_msg
                    warnings.append(f"core ({target_core_url}): {err_msg}")

            pack_res = await self.check_pack_updates(
                catalog_urls=catalog_urls,
                session=session,
                _persist=False,
            )
            warnings.extend(pack_res.get("warnings") or [])

            raw_snapshot: dict[str, Any] = {
                "last_checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "source": source,
                "core": core_info,
                "packs": pack_res.get("updates") or [],
                "warnings": warnings,
            }
            await self._save_cached_update_snapshot(raw_snapshot)
            return reconcile_update_snapshot(
                raw_snapshot,
                current_version=__version__,
                installed_packs=self.packs.packs,
                enabled=self.config.app.update_check_enabled,
                interval_hours=self.config.app.update_check_interval_hours,
                core_release_check_url=self.config.app.core_release_check_url,
                pack_catalog_urls=list(self.config.app.pack_catalog_urls),
            )

    async def _background_update_check_tick(self) -> None:
        if not self.config.app.update_check_enabled or self._reload_lock.locked():
            return
        from edbridge.core.updates import is_update_check_due

        cached = await self._load_cached_update_snapshot()
        if not is_update_check_due(
            cached, interval_hours=self.config.app.update_check_interval_hours
        ):
            return
        try:
            res = await self.check_all_updates(source="background")
            if res.get("total_updates_available", 0) > 0:
                logger.info(
                    "Background update check found %d update(s) (core=%s, packs=%d)",
                    res["total_updates_available"],
                    res.get("core", {}).get("latest_version")
                    if res.get("core_update_available")
                    else "current",
                    res.get("pack_updates_available", 0),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Opt-in background update check failed", exc_info=True)

    async def inspect_ebpack_url(
        self,
        url: str,
        *,
        expected_sha256: str = "",
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Download a remote ``.ebpack`` under SSRF policy and inspect/verify before install."""
        from edbridge.core.pack_catalog import download_ebpack_from_url

        raw_bytes, actual_sha = await download_ebpack_from_url(
            url,
            policy=self.config.effective_network_policy(),
            expected_sha256=expected_sha256,
            session=session,
        )
        report = await self.inspect_ebpack(raw_bytes)
        report["source_url"] = url.strip()
        report["archive_sha256"] = actual_sha
        return report

    async def install_ebpack_url(
        self,
        url: str,
        *,
        expected_sha256: str = "",
        expected_pack_id: str = "",
        overwrite: bool = True,
        session: Any | None = None,
    ) -> dict[str, Any]:
        """Download, verify (SSRF + SHA-256 + Ed25519), install, and hot-reload a remote pack."""
        from edbridge.core.pack_catalog import download_ebpack_from_url

        raw_bytes, actual_sha = await download_ebpack_from_url(
            url,
            policy=self.config.effective_network_policy(),
            expected_sha256=expected_sha256,
            session=session,
        )
        result = await self.install_ebpack(
            raw_bytes, overwrite=overwrite, expected_pack_id=expected_pack_id
        )
        result["source_url"] = url.strip()
        result["archive_sha256"] = actual_sha
        return result

    async def rollback_pack(self, pack_id: str) -> dict[str, Any]:
        """Restore a directory Bridge Pack to its verified rollback snapshot atomically."""
        async with self._reload_lock:
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise KeyError(f"Unknown pack '{pack_id}'")
            if loaded.source != "directory":
                raise PermissionError(
                    f"Pack '{pack_id}' is loaded from '{loaded.source}' and cannot be rolled "
                    "back via Studio (manage wheel packs with pip)"
                )
            if self._pack_rollback_paths(pack_id) is None:
                raise ValueError(f"Invalid pack_id '{pack_id}'")
            snap = self._load_verified_rollback_snapshot(pack_id)
            if snap is None:
                raise FileNotFoundError(
                    f"No valid rollback snapshot available for pack '{pack_id}'"
                )
            _meta, rollback_bytes = snap
            report = await self.inspect_ebpack(rollback_bytes)
            if not report.get("ok"):
                errs = "; ".join(report.get("errors") or ["Rollback snapshot verification failed"])
                raise ValueError(errs)
            resolved_pid = str(report.get("pack_id") or "").strip()
            if resolved_pid != pack_id.strip():
                raise ValueError(
                    f"Rollback snapshot pack_id mismatch: expected '{pack_id}', "
                    f"got '{resolved_pid}'"
                )
            previous_active_version = loaded.manifest.pack.version
            res = await self._install_ebpack_unlocked(
                rollback_bytes,
                pack_id=pack_id,
                report=report,
                overwrite=True,
            )
            return {
                **res,
                "rolled_back_from": previous_active_version,
                "rolled_back_to": res.get("version", ""),
            }

    async def uninstall_pack(self, pack_id: str) -> dict[str, Any]:
        """Uninstall a directory/.ebpack Bridge Pack from packs_dir and hot-reload."""
        async with self._reload_lock:
            loaded = self.packs.get(pack_id)
            if loaded is None:
                raise KeyError(f"Unknown pack '{pack_id}'")
            if loaded.source != "directory":
                raise PermissionError(
                    f"Pack '{pack_id}' is loaded from '{loaded.source}' and cannot be uninstalled "
                    "from disk via Studio (use pip uninstall for wheel packs)"
                )
            # Gate readers and drain active generation leases BEFORE stopping plugins/removing files
            self._runtime_ready.clear()
            try:
                await self._drain_generation_readers()
            except BaseException:
                if not self._runtime_degraded:
                    self._runtime_ready.set()
                raise
            packs_dir = self._resolved_packs_dir()
            removed: list[str] = []
            reloaded = False
            staged_moves: list[tuple[Path, Path]] = []
            stage_root = packs_dir / ".uninstall_tmp" / f"{pack_id}_{secrets.token_hex(6)}"

            def _stage_remove(cand: Path) -> None:
                stage_root.mkdir(parents=True, exist_ok=True)
                dest = stage_root / f"{len(staged_moves)}_{cand.name}"
                shutil.move(str(cand), str(dest))
                staged_moves.append((cand, dest))
                removed.append(str(cand))

            try:
                await self._stop_runtime_components()
                rb_dir = _safe_rel_path(packs_dir, ".rollback")
                referenced_rb_file = ""
                if rb_dir is not None and not rb_dir.is_symlink():
                    meta_cand = _safe_rel_path(rb_dir, f"{pack_id}.json")
                    if meta_cand is not None and meta_cand.is_file() and not meta_cand.is_symlink():
                        with contextlib.suppress(Exception):
                            meta_obj = json.loads(meta_cand.read_text(encoding="utf-8"))
                            if isinstance(meta_obj, dict):
                                raw_ref = str(meta_obj.get("archive_file") or "").strip()
                                if self._is_owned_rollback_archive_name(pack_id, raw_ref):
                                    referenced_rb_file = raw_ref

                for rel in (
                    f"{pack_id}.ebpack",
                    pack_id,
                    f".extracted/{pack_id}",
                    f".rollback/{pack_id}.ebpack",
                    f".rollback/{pack_id}.json",
                ):
                    cand = _safe_rel_path(packs_dir, rel)
                    if cand is None or not cand.exists():
                        continue
                    _stage_remove(cand)

                if rb_dir is not None and not rb_dir.is_symlink():
                    if referenced_rb_file:
                        ref_cand = _safe_rel_path(rb_dir, referenced_rb_file)
                        if (
                            ref_cand is not None
                            and ref_cand.is_file()
                            and not ref_cand.is_symlink()
                        ):
                            sibling_meta = _safe_rel_path(rb_dir, f"{ref_cand.stem}.json")
                            if sibling_meta is None or not sibling_meta.exists():
                                with contextlib.suppress(OSError):
                                    _stage_remove(ref_cand)
                    if rb_dir.is_dir():
                        gen_pattern = re.compile(
                            rf"^{re.escape(pack_id)}@[0-9a-f]{{16}}\.ebpack$"
                        )
                        with contextlib.suppress(OSError):
                            for gen_arc in rb_dir.iterdir():
                                if (
                                    gen_pattern.match(gen_arc.name)
                                    and gen_arc.is_file()
                                    and not gen_arc.is_symlink()
                                ):
                                    with contextlib.suppress(OSError):
                                        _stage_remove(gen_arc)

                if (
                    loaded.archive_path is not None
                    and loaded.archive_path.is_file()
                    and not loaded.archive_path.is_symlink()
                    and loaded.archive_path.resolve().is_relative_to(packs_dir)
                ):
                    _stage_remove(loaded.archive_path)
                # Also stage the exact loaded root if named differently from pack_id
                if loaded.root_dir.exists() and loaded.root_dir.is_relative_to(packs_dir):
                    _stage_remove(loaded.root_dir)
                from edbridge.core.registry import _PACK_SOURCE_FINDER

                _PACK_SOURCE_FINDER.unregister_prefix(f"edbridge_pack_{pack_id}")
                await self._reload_unlocked(self.config, already_stopped=True)
                reloaded = True
                if stage_root.exists():
                    shutil.rmtree(stage_root, ignore_errors=True)
                with contextlib.suppress(OSError):
                    if stage_root.parent.exists() and not any(stage_root.parent.iterdir()):
                        stage_root.parent.rmdir()
                return {"ok": True, "pack_id": pack_id, "removed": removed}
            finally:
                if not reloaded:
                    restore_failed = False
                    for orig_path, staged_path in reversed(staged_moves):
                        try:
                            if staged_path.exists():
                                orig_path.parent.mkdir(parents=True, exist_ok=True)
                                shutil.move(str(staged_path), str(orig_path))
                        except Exception:
                            restore_failed = True
                            logger.exception(
                                "Failed restoring staged pack path '%s' during rollback; "
                                "preserving staging directory '%s'",
                                orig_path,
                                stage_root,
                            )
                    if not restore_failed:
                        if stage_root.exists():
                            shutil.rmtree(stage_root, ignore_errors=True)
                        with contextlib.suppress(OSError):
                            if stage_root.parent.exists() and not any(stage_root.parent.iterdir()):
                                stage_root.parent.rmdir()
                    try:
                        await _run_cleanup_shielded(
                            self._reload_unlocked(
                                self.config, already_stopped=not self._runtime_needs_stop
                            )
                        )
                    except BaseException:
                        self._runtime_degraded = True
                        self._runtime_ready.set()

    def get_pack_recipe(self, pack_id: str, recipe_id: str) -> dict[str, Any]:
        """Parse a pack recipe and annotate any template/route/target ID conflicts."""
        loaded = self.packs.get(pack_id)
        if loaded is None:
            raise KeyError(f"Unknown pack '{pack_id}'")
        rec_spec = next(
            (r for r in loaded.manifest.recipes if r.recipe_id == recipe_id),
            None,
        )
        if rec_spec is None:
            raise KeyError(f"Unknown recipe '{recipe_id}' in pack '{pack_id}'")
        parsed = load_pack_recipe(loaded.root_dir, rec_spec, pack_id=pack_id)
        parsed["conflicts"] = {
            "templates": [tid for tid in parsed["templates"] if tid in self.config.templates],
            "routes": [rid for rid in parsed["routes"] if rid in self.config.routes],
            "targets": [tid for tid in parsed["targets"] if tid in self.config.targets],
        }
        return parsed

    async def apply_pack_recipe(
        self,
        pack_id: str,
        recipe_id: str,
        *,
        overwrite: bool = False,
        destination_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and import a Bridge Pack recipe's templates, routes, and targets."""
        if self.config_manager is None:
            raise RuntimeError("Config persistence is unavailable (no config_path configured)")
        parsed = self.get_pack_recipe(pack_id, recipe_id)

        validated_templates: dict[str, dict[str, Any]] = {}
        for tid, raw_tpl in parsed["templates"].items():
            tpl = ReportTemplate.model_validate({**raw_tpl, "template_id": tid})
            validated_templates[tid] = tpl.model_dump(mode="json", exclude={"template_id"})

        validated_targets: dict[str, dict[str, Any]] = {}
        for tid, raw_t in parsed["targets"].items():
            tcfg = TargetEntryConfig.model_validate(raw_t)
            validated_targets[tid] = tcfg.model_dump(mode="json", exclude_none=True)

        validated_routes: dict[str, dict[str, Any]] = {}
        for rid, raw_r in parsed["routes"].items():
            rcopy = dict(raw_r)
            if destination_id and not rcopy.get("destinations"):
                rcopy["destinations"] = [destination_id]
            rcfg = RouteEntryConfig.model_validate(rcopy)
            validated_routes[rid] = rcfg.model_dump(mode="json", exclude_none=True)

        applied = {"templates": [], "routes": [], "targets": []}
        skipped = {"templates": [], "routes": [], "targets": []}

        async with self.config_lock:
            snap = self.config_manager.snapshot()
            prev_cfg = self.config
            raw_cfg = self.config_manager.read_raw()
            for sec_name, items in (
                ("templates", validated_templates),
                ("targets", validated_targets),
                ("routes", validated_routes),
            ):
                if not items:
                    continue
                sec = raw_cfg.setdefault(sec_name, {})
                for item_id, payload in items.items():
                    if item_id in sec and not overwrite:
                        skipped[sec_name].append(item_id)
                        continue
                    sec[item_id] = payload
                    applied[sec_name].append(item_id)
            new_cfg = self.config_manager.save_raw(raw_cfg)
            self._reload_skipped_teardown = False
            try:
                await self.reload(new_cfg)
            except BaseException:
                self.config_manager.restore(snap)
                if not self._reload_skipped_teardown:
                    try:
                        await _run_cleanup_shielded(self.reload(prev_cfg))
                    except BaseException:
                        logger.exception(
                            "Failed restoring previous runtime config after recipe error"
                        )
                raise

        return {
            "ok": True,
            "pack_id": pack_id,
            "recipe_id": recipe_id,
            "applied": applied,
            "skipped": skipped,
        }

    def _is_setup_field_configured(self, plugin_id: str, field_key: str) -> bool:
        """Generic non-secret indicator of whether a plugin's setup field is configured."""
        plugin = self.registry.plugins.get(plugin_id)
        if plugin is None:
            return False
        try:
            probe = plugin.setup_contributions(
                {field_key: "__probe__", "ingest_token": "__probe__"}
            )
        except Exception:
            probe = {}
        if isinstance(probe, dict) and probe:
            probe_dests = probe.get("destinations")
            if isinstance(probe_dests, dict) and probe_dests:
                dest_plugins = {
                    str(v.get("plugin") or "")
                    for v in probe_dests.values()
                    if isinstance(v, dict) and v.get("plugin")
                }
                if any(did in self.config.destinations for did in probe_dests) or any(
                    d.plugin in dest_plugins for d in self.config.destinations.values()
                ):
                    return True
            probe_targets = probe.get("targets")
            if isinstance(probe_targets, dict) and probe_targets:
                target_plugins = {
                    str(v.get("plugin") or "")
                    for v in probe_targets.values()
                    if isinstance(v, dict) and v.get("plugin")
                }
                if any(tid in self.config.targets for tid in probe_targets) or any(
                    t.plugin in target_plugins for t in self.config.targets.values()
                ):
                    return True
            probe_env = probe.get("env")
            if isinstance(probe_env, dict) and probe_env:
                pcfg = self.config.plugins.get(plugin_id)
                boot = plugin.bootstrap_config() or {}
                boot_settings = boot.get("settings") if isinstance(boot, dict) else None
                if pcfg is not None and isinstance(boot_settings, dict):
                    for s_key, s_tmpl in boot_settings.items():
                        if not isinstance(s_tmpl, str):
                            continue
                        if any(f"${{{ek}" in s_tmpl for ek in probe_env):
                            val = str(pcfg.settings.get(s_key) or "").strip()
                            if val and not val.startswith("${"):
                                return True
        pcfg = self.config.plugins.get(plugin_id)
        if pcfg is not None:
            val = str(pcfg.settings.get(field_key) or "").strip()
            if val and not val.startswith("${"):
                return True
        return False

    def get_pack_setup_context(self, pack_ids: list[str] | None = None) -> dict[str, Any]:
        """Build non-secret post-install guided setup metadata for installed Bridge Packs."""
        all_serialized = self.packs.serialize_catalog()
        if pack_ids:
            wanted_order = [str(pid).strip() for pid in pack_ids if str(pid).strip()]
            by_id = {p["pack_id"]: p for p in all_serialized}
            selected_packs = [by_id[pid] for pid in wanted_order if pid in by_id]
        else:
            selected_packs = all_serialized

        pack_plugin_owner: dict[str, str] = {}
        for p in selected_packs:
            for p_entry in p.get("plugins") or []:
                pid = str(p_entry.get("plugin_id") or "").strip()
                if pid and pid not in pack_plugin_owner:
                    pack_plugin_owner[pid] = p["pack_id"]

        # Ordered candidate plugins: selected pack plugins first, then Core built-ins
        ordered_plugins: list[tuple[str, str, str]] = []
        seen_pids: set[str] = set()
        for pid, owner_pack_id in pack_plugin_owner.items():
            if pid in self.registry.plugins and pid not in seen_pids:
                seen_pids.add(pid)
                ordered_plugins.append((pid, "pack", owner_pack_id))
        for pid in self.registry.plugins:
            if pid in seen_pids:
                continue
            trust_meta = self._plugin_trust_status.get(pid, {})
            if trust_meta.get("status") == "builtin":
                seen_pids.add(pid)
                ordered_plugins.append((pid, "core", ""))

        setup_fields: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        post_setup_hints: list[str] = []
        for pid, source_kind, owner_pack_id in ordered_plugins:
            plugin = self.registry.plugins[pid]
            manifest = plugin.get_manifest()
            studio = manifest.studio
            for fld in studio.setup_fields:
                if fld.key in seen_keys:
                    continue
                seen_keys.add(fld.key)
                setup_fields.append(
                    {
                        "plugin_id": pid,
                        "plugin_name": manifest.name or pid,
                        "source": source_kind,
                        "pack_id": owner_pack_id,
                        "already_configured": self._is_setup_field_configured(pid, fld.key),
                        **fld.model_dump(mode="json"),
                    }
                )
            hint = studio.post_setup_hint.strip()
            if hint and hint not in post_setup_hints:
                post_setup_hints.append(hint)

        recipes_out: list[dict[str, Any]] = []
        companions_out: list[dict[str, Any]] = []
        for p in selected_packs:
            pid = p["pack_id"]
            for rec in p.get("recipes") or []:
                rid = str(rec.get("recipe_id") or "")
                try:
                    parsed = self.get_pack_recipe(pid, rid)
                except Exception:
                    continue
                tpl_ids = list(parsed["templates"].keys())
                rt_ids = list(parsed["routes"].keys())
                tgt_ids = list(parsed["targets"].keys())
                conflicts = parsed["conflicts"]
                total_items = len(tpl_ids) + len(rt_ids) + len(tgt_ids)
                total_conflicts = (
                    len(conflicts["templates"])
                    + len(conflicts["routes"])
                    + len(conflicts["targets"])
                )
                needs_dest = any(
                    not (rcfg.get("destinations") or [])
                    for rcfg in parsed["routes"].values()
                    if isinstance(rcfg, dict)
                )
                recipes_out.append(
                    {
                        "pack_id": pid,
                        "pack_name": p["name"],
                        "recipe_id": rid,
                        "name": parsed["name"],
                        "description": parsed.get("description") or "",
                        "templates": tpl_ids,
                        "routes": rt_ids,
                        "targets": tgt_ids,
                        "conflicts": conflicts,
                        "already_imported": total_items > 0 and total_conflicts == total_items,
                        "needs_destination": needs_dest,
                    }
                )
            for comp in p.get("companions") or []:
                ingestor_type = str(comp.get("ingestor_target_type") or "")
                ingest_ready = bool(
                    ingestor_type
                    and any(
                        t.plugin == ingestor_type
                        and bool(str(t.settings.get("ingest_token") or "").strip())
                        for t in self.config.targets.values()
                    )
                )
                companions_out.append(
                    {
                        "pack_id": pid,
                        "pack_name": p["name"],
                        "ingest_ready": ingest_ready,
                        **comp,
                    }
                )

        return {
            "packs": selected_packs,
            "setup_fields": setup_fields,
            "recipes": recipes_out,
            "companions": companions_out,
            "post_setup_hints": post_setup_hints,
            "existing_destinations": list(self.config.destinations.keys()),
            "existing_targets": list(self.config.targets.keys()),
            "existing_templates": list(self.config.templates.keys()),
            "existing_routes": list(self.config.routes.keys()),
        }

    async def apply_pack_setup(
        self,
        *,
        answers: dict[str, Any] | None = None,
        pack_ids: list[str] | None = None,
        recipes: list[dict[str, Any]] | None = None,
        destination_id: str | None = None,
    ) -> dict[str, Any]:
        """Atomically apply plugin setup contributions and optional starter recipes."""
        if self.config_manager is None:
            raise RuntimeError("Config persistence is unavailable (no config_path configured)")

        clean_answers = dict(answers or {})
        requested_recipes = list(recipes or [])

        # Determine eligible plugins: requested pack plugins + built-in core plugins
        eligible_pids: set[str] | None = None
        if pack_ids:
            wanted = {str(p).strip() for p in pack_ids if str(p).strip()}
            eligible_pids = set()
            for pid, meta in self._plugin_trust_status.items():
                if meta.get("status") == "builtin":
                    eligible_pids.add(pid)
            for pid_pack in wanted:
                loaded = self.packs.get(pid_pack)
                if loaded is None:
                    raise KeyError(f"Unknown pack '{pid_pack}'")
                for pspec in loaded.manifest.server.plugins:
                    eligible_pids.add(pspec.plugin_id)

        # Reuse any existing ingest token to avoid rotating paired companions
        existing_ingest_token = str(clean_answers.get("ingest_token") or "").strip()
        if not existing_ingest_token or existing_ingest_token.startswith("${"):
            existing_ingest_token = ""
            for tcfg in self.config.targets.values():
                tok = str(tcfg.settings.get("ingest_token") or "").strip()
                if tok and not tok.startswith("${"):
                    existing_ingest_token = tok
                    break
        if not existing_ingest_token:
            env_tok = os.environ.get("EDBRIDGE_INGEST_TOKEN", "").strip()
            if env_tok and not env_tok.startswith("${"):
                existing_ingest_token = env_tok
        effective_answers = {
            **clean_answers,
            "ingest_token": existing_ingest_token or generate_token(),
        }

        env_updates: dict[str, str] = {}
        contrib_sections: dict[str, dict[str, Any]] = {
            "plugins": {},
            "targets": {},
            "destinations": {},
            "destination_groups": {},
        }
        bootstrap_seeds: dict[str, dict[str, Any]] = {}
        for pid, plugin in self.registry.plugins.items():
            if eligible_pids is not None and pid not in eligible_pids:
                continue
            contrib = plugin.setup_contributions(effective_answers)
            if not isinstance(contrib, dict) or not contrib:
                continue
            boot = plugin.bootstrap_config()
            if isinstance(boot, dict) and boot:
                bootstrap_seeds[pid] = dict(boot)
            for ek, ev in (contrib.get("env") or {}).items():
                key_str = str(ek).strip()
                if key_str:
                    env_updates[key_str] = str(ev)
            for sec_name in ("plugins", "targets", "destinations", "destination_groups"):
                entries = contrib.get(sec_name)
                if isinstance(entries, dict):
                    for item_id, payload in entries.items():
                        if isinstance(payload, dict):
                            contrib_sections[sec_name][str(item_id)] = payload

        # Resolve destination for recipe routes with empty destinations
        explicit_dest = str(destination_id or "").strip()
        known_destinations = set(self.config.destinations.keys()) | set(
            contrib_sections["destinations"].keys()
        )
        if explicit_dest:
            if explicit_dest not in known_destinations:
                raise ValueError(f"Unknown destination '{explicit_dest}'")
            effective_dest_id: str | None = explicit_dest
        else:
            effective_dest_id = (
                next(iter(contrib_sections["destinations"]), None)
                or next(iter(self.config.destinations), None)
            )

        # Pre-validate all selected recipes before touching config
        prepared_recipes: list[
            tuple[
                str,
                str,
                bool,
                dict[str, dict[str, Any]],
                dict[str, dict[str, Any]],
                dict[str, dict[str, Any]],
            ]
        ] = []
        for idx, rec_req in enumerate(requested_recipes):
            if not isinstance(rec_req, dict):
                raise ValueError(f"recipes[{idx}] must be an object")
            r_pack = str(rec_req.get("pack_id") or "").strip()
            r_id = str(rec_req.get("recipe_id") or "").strip()
            if not r_pack or not r_id:
                raise ValueError(f"recipes[{idx}] requires 'pack_id' and 'recipe_id'")
            r_overwrite = bool(rec_req.get("overwrite", False))
            parsed = self.get_pack_recipe(r_pack, r_id)

            v_tpls: dict[str, dict[str, Any]] = {}
            for tid, raw_tpl in parsed["templates"].items():
                tpl = ReportTemplate.model_validate({**raw_tpl, "template_id": tid})
                v_tpls[tid] = tpl.model_dump(mode="json", exclude={"template_id"})

            v_tgts: dict[str, dict[str, Any]] = {}
            for tid, raw_t in parsed["targets"].items():
                tcfg = TargetEntryConfig.model_validate(raw_t)
                v_tgts[tid] = tcfg.model_dump(mode="json", exclude_none=True)

            v_rts: dict[str, dict[str, Any]] = {}
            for rid, raw_r in parsed["routes"].items():
                rcopy = dict(raw_r)
                if effective_dest_id and not rcopy.get("destinations"):
                    rcopy["destinations"] = [effective_dest_id]
                rcfg = RouteEntryConfig.model_validate(rcopy)
                v_rts[rid] = rcfg.model_dump(mode="json", exclude_none=True)

            prepared_recipes.append((r_pack, r_id, r_overwrite, v_tpls, v_tgts, v_rts))

        recipes_applied: list[dict[str, Any]] = []
        recipes_skipped: list[dict[str, Any]] = []

        async with self.config_lock:
            snap = self.config_manager.snapshot()
            prev_cfg = self.config
            raw_cfg = self.config_manager.read_raw()
            saved = False
            try:
                # Seed bootstrap_config() for contributing pack plugins not yet in config.yaml
                # so ${ENV_VAR} references (e.g. plugin API keys) bind on reload.
                for pid_k, boot_entry in bootstrap_seeds.items():
                    sec = raw_cfg.setdefault("plugins", {})
                    if pid_k not in sec:
                        sec[pid_k] = boot_entry
                # Merge plugin setup contributions safely
                for pid_k, p_entry in contrib_sections["plugins"].items():
                    sec = raw_cfg.setdefault("plugins", {})
                    raw_existing = sec.get(pid_k)
                    existing_p = dict(raw_existing) if isinstance(raw_existing, dict) else {}
                    existing_p.update(p_entry)
                    sec[pid_k] = existing_p
                for sec_name in ("targets", "destinations", "destination_groups"):
                    if contrib_sections[sec_name]:
                        raw_cfg.setdefault(sec_name, {}).update(contrib_sections[sec_name])

                # Merge validated recipes
                for r_pack, r_id, r_overwrite, v_tpls, v_tgts, v_rts in prepared_recipes:
                    rec_applied: dict[str, list[str]] = {
                        "templates": [],
                        "targets": [],
                        "routes": [],
                    }
                    rec_skipped: dict[str, list[str]] = {
                        "templates": [],
                        "targets": [],
                        "routes": [],
                    }
                    for sec_name, items in (
                        ("templates", v_tpls),
                        ("targets", v_tgts),
                        ("routes", v_rts),
                    ):
                        if not items:
                            continue
                        sec = raw_cfg.setdefault(sec_name, {})
                        for item_id, payload in items.items():
                            if item_id in sec and not r_overwrite:
                                rec_skipped[sec_name].append(item_id)
                                continue
                            sec[item_id] = payload
                            rec_applied[sec_name].append(item_id)
                    if any(rec_applied.values()):
                        recipes_applied.append(
                            {"pack_id": r_pack, "recipe_id": r_id, **rec_applied}
                        )
                    if any(rec_skipped.values()):
                        recipes_skipped.append(
                            {"pack_id": r_pack, "recipe_id": r_id, **rec_skipped}
                        )

                new_cfg = self.config_manager.save_raw(
                    raw_cfg, env_updates=env_updates or None
                )
                saved = True
                self._reload_skipped_teardown = False
                await self.reload(new_cfg)
            except BaseException:
                self.config_manager.restore(snap)
                if saved and not self._reload_skipped_teardown:
                    with contextlib.suppress(BaseException):
                        await _run_cleanup_shielded(self.reload(prev_cfg))
                raise

        return {
            "ok": True,
            "env_keys_updated": sorted(env_updates.keys()),
            "destinations_updated": sorted(contrib_sections["destinations"].keys()),
            "targets_updated": sorted(contrib_sections["targets"].keys()),
            "recipes_applied": recipes_applied,
            "recipes_skipped": recipes_skipped,
            "effective_destination_id": effective_dest_id,
            "context": self.get_pack_setup_context(pack_ids=pack_ids),
        }

    def resolve_pack_studio_asset(self, pack_id: str, rel_path: str) -> Path | None:
        return self.packs.resolve_studio_asset(pack_id, rel_path)

    def build_pack_companion_download(
        self, pack_id: str, companion_id: str
    ) -> tuple[bytes, str, str, str] | None:
        """Build immutable companion archive: (bytes, filename, sha256, pack_tree_sha256)."""
        loaded = self.packs.get(pack_id)
        if loaded is None:
            return None
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return None
        raw, filename, sha = build_companion_archive(loaded.root_dir, comp)
        return raw, filename, sha, loaded.tree_sha256

    def render_pack_companion_config(
        self, pack_id: str, companion_id: str, variables: dict[str, Any]
    ) -> tuple[str, str] | None:
        loaded = self.packs.get(pack_id)
        if loaded is None:
            return None
        comp = next(
            (c for c in loaded.manifest.data.companions if c.companion_id == companion_id),
            None,
        )
        if comp is None:
            return None
        return render_companion_config(loaded.root_dir, comp, variables)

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

    def get_sources_overview(
        self, *, allowed_targets: set[str] | None = None
    ) -> dict[str, Any]:
        """Return readiness summary for every enabled data plugin plus active session info.

        When ``allowed_targets`` is provided (non-admin callers), session status and
        active context are strictly scoped to those target IDs with no cross-target fallback.
        """
        plugins_out: list[dict[str, Any]] = []
        all_targets = self.targets.list_all()
        for pid, plugin in self.registry.plugins.items():
            prefix = f"{pid}."
            owned = [t for t in all_targets if t.plugin.startswith(prefix)]
            if allowed_targets is not None:
                owned = [t for t in owned if t.target_id in allowed_targets]
                if not owned:
                    continue
                scoped_status_fn = getattr(plugin, "data_source_status_for_targets", None)
                if callable(scoped_status_fn):
                    st = scoped_status_fn(allowed_targets)
                else:
                    # Never fall back to global data_source_status() for restricted callers,
                    # as global plugin status can contain account/commander identity metadata.
                    enabled_owned = [t for t in owned if t.enabled]
                    st = {
                        "ready": bool(enabled_owned),
                        "mode": "scoped",
                        "detail": (
                            f"{len(enabled_owned)} of {len(owned)} authorized source(s) enabled"
                        ),
                    }
            else:
                st = plugin.data_source_status()
            if st is None:
                continue
            manifest = self.registry.manifests.get(pid) or plugin.get_manifest()
            plugins_out.append(
                {
                    "plugin_id": pid,
                    "name": manifest.name,
                    "group": manifest.group,
                    "description": manifest.description,
                    **st,
                    "auto_sources": [
                        {
                            "target_id": t.target_id,
                            "plugin": t.plugin,
                            "label": t.metadata.get("label") or t.target_id,
                        }
                        for t in owned
                        if t.metadata.get("auto")
                    ],
                    "custom_sources": [
                        {
                            "target_id": t.target_id,
                            "plugin": t.plugin,
                            "enabled": t.enabled,
                        }
                        for t in owned
                        if not t.metadata.get("auto")
                    ],
                }
            )
        contexts: dict[str, dict[str, Any]] = {}
        for pid, plugin in self.registry.plugins.items():
            try:
                if allowed_targets is not None:
                    scoped_ctx_fn = getattr(plugin, "active_context_for_targets", None)
                    ctx_data = scoped_ctx_fn(allowed_targets) if callable(scoped_ctx_fn) else None
                else:
                    ctx_data = plugin.active_context()
            except Exception:
                logger.exception("active_context() failed for plugin '%s'", pid)
                continue
            if ctx_data:
                contexts[pid] = ctx_data
        # ``active_session`` = first plugin-reported context (kept for UI compatibility)
        active_session = next(iter(contexts.values()), None)
        return {"plugins": plugins_out, "contexts": contexts, "active_session": active_session}

    def _load_templates(self) -> None:
        self.templates.clear()
        for tid, raw in self.config.templates.items():
            if tid in self._plugin_formatter_names:
                logger.warning(
                    "Skipping report template '%s': conflicts with a registered plugin formatter",
                    tid,
                )
                continue
            try:
                tpl = ReportTemplate.model_validate({**raw, "template_id": tid})
                self.templates[tid] = tpl
                self.registry.register_formatter(tid, TemplateFormatter(tpl))
            except Exception:
                logger.exception("Failed to load report template '%s'", tid)

    async def _cancel_delivery_wake(self) -> None:
        self._delivery_wake_pending = False
        task = self._delivery_wake_task
        self._delivery_wake_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _stop_runtime_components(self) -> None:
        await self._cancel_delivery_wake()
        self.timers.cancel_owner("core.delivery")
        self.timers.cancel_owner("core.updates")
        await self.scheduler.stop()
        for plugin in reversed(list(self.registry.plugins.values())):
            try:
                await plugin.stop()
            except Exception:
                logger.exception("Error stopping plugin '%s' during reload", plugin.plugin_id)
            self.timers.cancel_owner(plugin.plugin_id)
            self.bus.unsubscribe_owner(plugin.plugin_id)
        self._runtime_needs_stop = False

    async def reload(self, new_config: BridgeConfig) -> None:
        """Hot-reload targets, plugins, templates, and routes without stopping HTTP/SQLite."""
        async with self._reload_lock:
            await self._reload_unlocked(
                new_config,
                keep_closed_on_error=self._keep_closed_on_reload_error,
            )

    async def _reload_unlocked(
        self,
        new_config: BridgeConfig,
        *,
        already_stopped: bool = False,
        keep_closed_on_error: bool = False,
    ) -> None:
        self._reload_skipped_teardown = False
        # Revalidate HTTP auth/bind deployment invariants BEFORE stopping any runtime component
        # so an unsafe runtime auth_mode/api_token change fails closed without service disruption.
        try:
            hosts_to_check: list[str] = []
            if self._active_http_host:
                hosts_to_check.append(self._active_http_host)
            if (
                new_config.interfaces.http.enabled
                and new_config.interfaces.http.host
                and new_config.interfaces.http.host not in hosts_to_check
            ):
                hosts_to_check.append(new_config.interfaces.http.host)
            if hosts_to_check:
                eff_token = (
                    new_config.interfaces.http.api_token or self._active_http_fallback_token or ""
                ).strip()
                has_admin = await self.auth.has_any_admin()
                setup_token_configured = bool(os.environ.get("EDBRIDGE_SETUP_TOKEN", "").strip())
                for bind_host in hosts_to_check:
                    validate_http_deployment_security(
                        host=bind_host,
                        auth_mode=new_config.interfaces.http.auth_mode,
                        api_token=eff_token,
                        has_admin=has_admin,
                        setup_token_configured=setup_token_configured,
                    )
        except BaseException:
            self._reload_skipped_teardown = True
            raise

        # Gate request readers and drain active generation leases BEFORE teardown so no
        # in-flight authorized handler observes stopping or half-built runtime state.
        if not already_stopped:
            self._runtime_ready.clear()
            try:
                await self._drain_generation_readers()
            except BaseException:
                self._reload_skipped_teardown = True
                if not self._runtime_degraded:
                    self._runtime_ready.set()
                raise
        try:
            prev_paused = self.scheduler.paused_routes
            old_target_tokens = {
                t.target_id: (bool(t.enabled), str(t.settings.get("ingest_token") or ""))
                for t in self.targets.list_all()
            }
            if not already_stopped:
                await self._stop_runtime_components()

            old_api_token = self.config.interfaces.http.api_token or ""
            old_auth_mode = self.config.interfaces.http.auth_mode
            new_api_token = new_config.interfaces.http.api_token or ""
            if new_api_token != old_api_token:
                self.stream_hub.close_user("api-token")
            if new_config.interfaces.http.auth_mode != old_auth_mode:
                self.stream_hub.close_user("local-admin")
            self.bus.configure(
                require_signed=new_config.app.require_signed_bus,
                max_concurrency=new_config.app.bus_max_concurrency,
                handler_timeout_seconds=new_config.app.bus_handler_timeout_seconds,
            )
            self.session_keys.revoke_all_bus_sessions()
            self.registry_signer = await resolve_registry_signer(self.state)
            self._host_bus_session = self.session_keys.issue_bus_session("core.cloudevents")

            # Swap config, targets, registry, and pipeline synchronously in one turn
            self.config = new_config
            self._plugin_trust_status.clear()
            self._pack_verified_plugins.clear()
            self._plugin_config_keys.clear()
            self._plugin_formatter_names.clear()
            self.packs.clear()
            self.targets = TargetRegistry()
            self.registry = PluginRegistry()
            self.pipeline = Pipeline(
                self.registry,
                self.targets,
                new_config.destinations,
                self.state,
                destination_groups=new_config.destination_groups,
                campaigns=new_config.campaigns,
                retry_enabled=new_config.app.delivery_retry_enabled,
                retry_max_attempts=new_config.app.delivery_retry_max_attempts,
                retry_backoff_seconds=new_config.app.delivery_retry_backoff_seconds,
                active_deliveries=self._active_deliveries,
                on_delivery_finished=self._wake_delivery_dispatcher,
                on_execution_finished=self._on_pipeline_execution_finished,
            )
            self.scheduler = RouteScheduler(
                new_config.routes,
                self.bus,
                self.timers,
                self.pipeline,
                self.registry,
                self.targets,
                self.state,
                initial_paused=prev_paused,
            )
            self._register_configured_targets()
            new_target_tokens = {
                t.target_id: (bool(t.enabled), str(t.settings.get("ingest_token") or ""))
                for t in self.targets.list_all()
            }
            for tid, prev_state in old_target_tokens.items():
                cur_state = new_target_tokens.get(tid)
                if cur_state is None or cur_state != prev_state:
                    self.session_keys.revoke_ingest_sessions_for_target(tid)
            self._external_plugin_ids = set(self._base_external_plugin_ids)
            self._plugin_factories = list(self._base_plugin_factories)
            self._plugin_instances = [
                item() if isinstance(item, type) else item for item in self._base_plugin_factories
            ]
            await self._discover_and_load_packs()
            self._runtime_needs_stop = True
            await self._initialize_and_register_plugins()
            self._sync_ai_skills()
            if self._sources_started:
                await self._start_aligned_plugins()
                await self.scheduler.start()
                self._start_core_timers()
            # Publish the complete runtime generation only after full startup succeeds.
            self._publish_simulation_snapshot()
            self._runtime_degraded = False
            self._runtime_ready.set()
        except BaseException:
            self._runtime_degraded = True
            if not keep_closed_on_error:
                self._runtime_ready.set()
            raise
        await self.refresh_outbox_counts()
        if not self._suppress_reload_stream_refresh:
            self.notify_stream_refresh(
                ["status", "routes", "timers", "deliveries", "packs"], reason="reload"
            )
        logger.info("ED-Bridge configuration hot-reloaded")

    async def needs_setup(self) -> bool:
        if self.config.interfaces.http.auth_mode == "remote":
            return not await self.auth.has_any_admin()
        return False

    def get_studio_ui_catalog(self) -> dict[str, Any]:
        """Aggregate declarative Web Studio UI metadata from currently enabled plugins."""
        tabs: list[dict[str, Any]] = []
        setup_fields: list[dict[str, Any]] = []
        target_actions: list[dict[str, Any]] = []
        template_presets: list[dict[str, Any]] = []
        sample_replays: list[dict[str, Any]] = []
        editors: list[dict[str, Any]] = []
        post_setup_hints: list[str] = []
        seen_tabs: set[str] = set()
        seen_fields: set[str] = set()
        seen_editors: set[str] = set()

        enabled_ids = set(self.registry.plugins.keys())
        pack_tabs = self.packs.collect_studio_tabs(enabled_plugin_ids=enabled_ids)
        for ptab in pack_tabs:
            if ptab["tab_id"] not in seen_tabs:
                seen_tabs.add(ptab["tab_id"])
                tabs.append(ptab)

        for plugin in self.registry.plugins.values():
            studio = plugin.get_manifest().studio
            for tab in studio.tabs:
                if tab.tab_id in seen_tabs or (tab.component and tab.component in seen_tabs):
                    continue
                seen_tabs.add(tab.tab_id)
                if tab.component:
                    seen_tabs.add(tab.component)
                clean_entry = tab.entry_asset.replace("\\", "/").lstrip("/")
                tabs.append(
                    {
                        "plugin_id": plugin.plugin_id,
                        **tab.model_dump(mode="json"),
                        "entry_url": (
                            f"/api/v1/plugins/{plugin.plugin_id}/editor-assets/{clean_entry}"
                            if clean_entry
                            else ""
                        ),
                    }
                )
            for fld in studio.setup_fields:
                if fld.key not in seen_fields:
                    seen_fields.add(fld.key)
                    setup_fields.append(
                        {"plugin_id": plugin.plugin_id, **fld.model_dump(mode="json")}
                    )
            for ta in studio.target_actions:
                target_actions.append(
                    {"plugin_id": plugin.plugin_id, **ta.model_dump(mode="json")}
                )
            for preset in studio.template_presets:
                template_presets.append(
                    {"plugin_id": plugin.plugin_id, **preset.model_dump(mode="json")}
                )
            if studio.sample_replay is not None:
                sample_replays.append(
                    {
                        "plugin_id": plugin.plugin_id,
                        **studio.sample_replay.model_dump(mode="json"),
                    }
                )
            if not hasattr(plugin, "rpc_call"):
                for ed in studio.editors:
                    if ed.editor_id not in seen_editors:
                        seen_editors.add(ed.editor_id)
                        clean_entry = ed.entry_asset.replace("\\", "/").lstrip("/")
                        editors.append(
                            {
                                "plugin_id": plugin.plugin_id,
                                **ed.model_dump(mode="json"),
                                "entry_url": (
                                    f"/api/v1/plugins/{plugin.plugin_id}/editor-assets/{clean_entry}"
                                    if clean_entry
                                    else ""
                                ),
                            }
                        )
            if studio.post_setup_hint.strip():
                post_setup_hints.append(studio.post_setup_hint.strip())

        overrides = self.packs.merged_overrides(
            enabled_plugin_ids=enabled_ids,
            admin_branding=self.config.app.branding,
            admin_vocabulary=self.config.app.vocabulary,
        )
        return {
            "tabs": tabs,
            "setup_fields": setup_fields,
            "target_actions": target_actions,
            "template_presets": template_presets,
            "sample_replays": sample_replays,
            "editors": editors,
            "post_setup_hints": post_setup_hints,
            "branding": overrides["branding"],
            "vocabulary": overrides["vocabulary"],
            "member_profile_schema": overrides["member_profile_schema"],
            "packs": self.packs.serialize_catalog(),
            "suggested_allowed_hosts": self.packs.suggested_allowed_hosts(),
            "ai": {
                "enabled": self.config.ai.enabled,
                "active": self.ai.is_active,
                "provider": self.config.ai.provider,
                "model": self.config.ai.model,
                "mode": self.config.ai.mode,
            },
        }

    def resolve_plugin_editor_asset(self, plugin_id: str, rel_path: str) -> Path | None:
        """Safely resolve a file inside an enabled in-process plugin's ``studio_assets/`` dir."""
        plugin = self.registry.plugins.get(plugin_id)
        if plugin is None or hasattr(plugin, "rpc_call"):
            return None
        studio = plugin.get_manifest().studio
        if not studio.editors:
            return None
        clean = (rel_path or "").replace("\\", "/").lstrip("/")
        if not clean or ".." in Path(clean).parts:
            return None
        src_file = inspect.getsourcefile(type(plugin))
        if not src_file:
            return None
        plugin_root = Path(src_file).resolve().parent
        assets_root = (plugin_root / "studio_assets").resolve()
        if not assets_root.is_relative_to(plugin_root) or not assets_root.is_dir():
            return None
        candidate = (assets_root / clean).resolve()
        if not candidate.is_relative_to(assets_root) or not candidate.is_file():
            return None
        return candidate

    def get_schema_catalog(self) -> dict[str, Any]:
        from edbridge.core.auth import ALL_CAMPAIGN_PERMISSIONS, PERMISSION_PRESETS
        from edbridge.core.events import DestinationCategory

        schemas = self.registry.config_schemas()
        # Include config schemas for disabled plugins so the UI can still configure & re-enable them
        for plugin in self._plugin_instances:
            if plugin.plugin_id not in self.registry.plugins:
                try:
                    p_schemas = plugin.config_schemas()
                    if isinstance(p_schemas, dict):
                        for k, v in p_schemas.items():
                            if isinstance(v, dict) and isinstance(schemas.get(k), dict):
                                for inner_k, inner_v in v.items():
                                    schemas[k].setdefault(inner_k, inner_v)
                            else:
                                schemas.setdefault(k, v)
                except Exception:
                    pass
        return {
            "plugin_api_version": PLUGIN_API_VERSION,
            "plugins": self.list_plugins(),
            "config_schemas": schemas,
            "type_catalog": self.registry.types.export_catalog(),
            "formatters": self.registry.list_formatters(),
            "enrichers": self.registry.list_enrichers(),
            "pollers": sorted(self.registry.pollers.keys()),
            "sink_types": self.registry.list_sink_types(),
            "destination_formats": {
                k: v.model_dump(mode="json") for k, v in self._destination_formats.items()
            },
            "destination_instance_formats": {
                k: v.model_dump(mode="json") for k, v in self._instance_destination_formats.items()
            },
            "destination_categories": [c.value for c in DestinationCategory],
            "destination_groups": {
                k: v.model_dump(mode="json") for k, v in self.config.destination_groups.items()
            },
            "campaigns": self.list_campaigns(),
            "all_permissions": ALL_CAMPAIGN_PERMISSIONS,
            "permission_presets": PERMISSION_PRESETS,
            "templates": {k: v.model_dump(mode="json") for k, v in self.templates.items()},
            "studio_ui": self.get_studio_ui_catalog(),
        }

    def get_event_samples(self, event_type: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return self.bus.get_samples(event_type)

    async def shutdown(self) -> None:
        if not self._running and not self._initialized_resources:
            return
        await self._teardown()
        logger.info("ED-Bridge stopped")

    async def _teardown(self) -> None:
        self._running = False
        self._initialized_resources = False
        self._sources_started = False
        self._interfaces_started = False

        # Close active SSE client streams first so HTTP runner.cleanup() never waits on them.
        self.stream_hub.close_all()

        # 1. Stop external producers (HTTP/Discord/CLI interfaces and background timers)
        #    so no new events enter the bus while we drain already-accepted work.
        for iface in reversed(self._interfaces):
            try:
                await iface.stop()
            except Exception:
                logger.exception("Error stopping interface '%s'", iface.interface_id)
            self.timers.cancel_owner(f"interface.{iface.interface_id}")

        await self._cancel_delivery_wake()
        self.timers.cancel_owner("core.delivery")
        self.timers.cancel_owner("core.updates")
        self.timers.cancel_owner("core.maintenance")
        for plugin in self.registry.plugins.values():
            self.timers.cancel_owner(plugin.plugin_id)

        # 2. Drain & stop EventBus while subscribers and sink plugins are still alive
        #    so accepted events are delivered rather than silently dropped on shutdown.
        self.last_shutdown_undelivered = list(await self.bus.stop())
        if self.last_shutdown_undelivered:
            logger.warning(
                "BridgeApp shutdown left %d undelivered EventBus event(s)",
                len(self.last_shutdown_undelivered),
            )

        # 3. Tear down scheduler, plugins, remaining timers, session keys, and SQLite.
        try:
            await self.scheduler.stop()
        except Exception:
            logger.exception("Error stopping scheduler during teardown")

        for plugin in reversed(list(self.registry.plugins.values())):
            try:
                await plugin.stop()
            except Exception:
                logger.exception("Error stopping plugin '%s'", plugin.plugin_id)
            self.timers.cancel_owner(plugin.plugin_id)
            self.bus.unsubscribe_owner(plugin.plugin_id)

        self.session_keys.revoke_all_bus_sessions()
        self.session_keys.revoke_all_ingest_sessions()
        await self.timers.stop_all()
        await self.state.close()

    # --- Inspection ---

    def get_status(self) -> dict[str, Any]:
        uptime = (time.monotonic() - self._started_at) if self._started_at is not None else 0.0
        return {
            "name": self.config.app.name,
            "version": __version__,
            "plugin_api_version": PLUGIN_API_VERSION,
            "running": self._running,
            "uptime_seconds": round(uptime, 2),
            "plugins": len(self.registry.plugins),
            "targets": len(self.targets.list_all(enabled_only=True)),
            "routes": len(self.config.routes),
            "campaigns": len(self.config.campaigns),
            "timers": len(self.timers.list_timers()),
            "bus_pending": self.bus.pending_count,
            "bus_rejected": self.bus.rejected_count,
            "plugin_trust_mode": self.config.app.plugin_trust_mode,
            "require_signed_bus": self.config.app.require_signed_bus,
            "delivery_retry_enabled": self.config.app.delivery_retry_enabled,
            "pending_retries": self._outbox_counts.get("pending", 0),
            "dead_letters": self._outbox_counts.get("dead_letter", 0),
            "uncertain_deliveries": self._outbox_counts.get("uncertain", 0),
            "ai_enabled": self.config.ai.enabled,
            "ai_mode": self.config.ai.mode,
            "ai_provider": self.config.ai.provider,
            "ai_model": self.config.ai.model,
        }

    def list_plugins(self) -> list[dict[str, Any]]:
        out = self.registry.summary()
        seen: set[str] = set()
        for entry in out:
            pid = entry["plugin_id"]
            seen.add(pid)
            cfg_key = self._plugin_config_keys.get(pid, pid)
            seen.add(cfg_key)
            reg_plugin = self.registry.plugins.get(pid)
            entry["config_key"] = cfg_key
            entry["enabled"] = True
            entry["isolation"] = getattr(reg_plugin, "runtime_mode", "in_process")
            entry["endpoint"] = getattr(reg_plugin, "remote_endpoint", None)
            entry["trust"] = self._plugin_trust_status.get(
                pid, {"status": "unknown", "detail": ""}
            )
        # Include disabled or trust-blocked plugins so operators can inspect/re-enable them
        for plugin in self._plugin_instances:
            pid = plugin.plugin_id
            if pid in seen:
                continue
            seen.add(pid)
            pcfg = self.config.plugins.get(pid)
            is_enabled = True if pcfg is None else bool(pcfg.enabled)
            manifest = plugin.get_manifest()
            report = self.registry.alignments.get(pid)
            trust = self._plugin_trust_status.get(
                pid,
                {
                    "status": "builtin" if pid not in self._external_plugin_ids else "unsigned",
                    "detail": "disabled" if not is_enabled else "",
                },
            )
            out.append(
                {
                    "plugin_id": pid,
                    "config_key": pid,
                    "name": manifest.name,
                    "version": manifest.version,
                    "api_version": manifest.api_version,
                    "description": manifest.description,
                    "tags": list(manifest.tags),
                    "license": manifest.license,
                    "enabled": is_enabled,
                    "isolation": pcfg.isolation if pcfg else "in_process",
                    "endpoint": pcfg.endpoint if (pcfg and pcfg.isolation == "remote") else None,
                    "blocked": is_enabled and (report is not None and not report.ok),
                    "default_permissions": [p.value for p in plugin.default_permissions],
                    "manifest": manifest.model_dump(mode="json"),
                    "alignment": report.to_dict() if report is not None else None,
                    "trust": trust,
                }
            )
        # Surface declarative remote/subprocess plugins that failed to start or were disabled
        for pid, pcfg in self.config.plugins.items():
            if pid in seen or pcfg.isolation == "in_process":
                continue
            seen.add(pid)
            report = self.registry.alignments.get(pid)
            trust = self._plugin_trust_status.get(
                pid,
                {
                    "status": "disabled" if not pcfg.enabled else "unknown",
                    "detail": pcfg.endpoint or pcfg.spec or "",
                },
            )
            out.append(
                {
                    "plugin_id": pid,
                    "config_key": pid,
                    "name": pid,
                    "version": "0.0.0",
                    "api_version": PLUGIN_API_VERSION,
                    "description": f"Declarative {pcfg.isolation} plugin",
                    "tags": [pcfg.isolation],
                    "license": "",
                    "enabled": bool(pcfg.enabled),
                    "isolation": pcfg.isolation,
                    "endpoint": pcfg.endpoint if pcfg.isolation == "remote" else None,
                    "blocked": bool(pcfg.enabled) and (report is not None and not report.ok),
                    "default_permissions": [],
                    "manifest": None,
                    "alignment": report.to_dict() if report is not None else None,
                    "trust": trust,
                }
            )
        # Surface drop-in plugins blocked BEFORE import (zero untrusted code execution)
        for pid, trust in self._plugin_trust_status.items():
            if pid in seen:
                continue
            seen.add(pid)
            report = self.registry.alignments.get(pid)
            out.append(
                {
                    "plugin_id": pid,
                    "config_key": pid,
                    "name": pid,
                    "version": "0.0.0",
                    "api_version": PLUGIN_API_VERSION,
                    "description": "Drop-in plugin blocked before import by trust policy",
                    "tags": ["external", "blocked"],
                    "license": "",
                    "enabled": True,
                    "isolation": "in_process",
                    "endpoint": None,
                    "blocked": True,
                    "default_permissions": [],
                    "manifest": None,
                    "alignment": report.to_dict() if report is not None else None,
                    "trust": trust,
                }
            )
        return out

    def list_targets(self) -> list[dict[str, Any]]:
        return [
            {
                "target_id": t.target_id,
                "plugin": t.plugin,
                "enabled": t.enabled,
                "tags": t.tags,
                "auto": bool(t.metadata.get("auto", False)),
                "label": t.metadata.get("label") or t.target_id,
            }
            for t in self.targets.list_all()
        ]

    def list_routes(self) -> list[dict[str, Any]]:
        return self.scheduler.list_routes()

    def list_campaigns(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cid, camp in self.config.campaigns.items():
            out.append({"campaign_id": cid, **camp.model_dump(mode="json")})
        return out

    def list_extensions(self) -> list[dict[str, Any]]:
        return self.extensions.describe_all(self.config, set(self.registry.plugins.keys()))

    async def analyze_target_url(
        self, url: str, *, auth_header: str = "", token: str = ""
    ) -> dict[str, Any]:
        return await analyze_target_url(
            url,
            auth_header=auth_header,
            token=token,
            plugins=self.registry.plugins.values(),
            network_policy=self.config.effective_network_policy(),
        )

    def list_timers(self) -> list[dict[str, Any]]:
        return self.timers.list_timers()

    async def get_run_history(
        self,
        limit: int = 50,
        route_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self.state.get_run_history(
            limit=limit, route_id=route_id, campaign_id=campaign_id, status=status
        )

    async def get_run_history_filtered(
        self,
        *,
        limit: int = 50,
        route_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        predicate: Callable[[dict[str, Any]], bool],
        page_size: int = 250,
    ) -> list[dict[str, Any]]:
        return await self.state.get_run_history_filtered(
            limit=limit,
            route_id=route_id,
            campaign_id=campaign_id,
            status=status,
            predicate=predicate,
            page_size=page_size,
        )

    # --- Delivery Retry & Dead-Letter Queue ---

    def _start_core_timers(self) -> None:
        # Always run the outbox dispatcher timer when runtime sources are active, even when
        # delivery_retry_enabled is False: queued first attempts (e.g. an update serialized behind
        # an in-flight update or delayed by Retry-After) must still be dispatched, while retries
        # (attempts >= 1) are filtered out unless delivery_retry_enabled is True.
        self.timers.cancel_owner("core.delivery")
        self.timers.spawn_interval(
            "core.delivery",
            "delivery_retry",
            15.0,
            self._delivery_retry_tick,
            run_immediately=False,
            overlap_policy="skip",
            metadata={"purpose": "delivery_retry_worker"},
        )
        # Strictly opt-in background update checks (Core release + signed Pack catalogs).
        self.timers.cancel_owner("core.updates")
        if self.config.app.update_check_enabled:
            interval_s = max(3600.0, float(self.config.app.update_check_interval_hours) * 3600.0)
            self.timers.spawn_interval(
                "core.updates",
                "background_update_check",
                interval_s,
                self._background_update_check_tick,
                run_immediately=True,
                overlap_policy="skip",
                metadata={"purpose": "opt_in_update_check"},
            )

    def _wake_delivery_dispatcher(self) -> None:
        """Immediately schedule a background outbox drain when a serialized update completes."""
        if not self._sources_started or self._reload_lock.locked():
            return
        self._delivery_wake_pending = True
        if self._delivery_wake_task is not None and not self._delivery_wake_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._delivery_wake_task = loop.create_task(
            self._run_delivery_wake(), name="core.delivery.wake"
        )

    async def _run_delivery_wake(self) -> None:
        try:
            while self._delivery_wake_pending and self._sources_started:
                self._delivery_wake_pending = False
                if self._reload_lock.locked():
                    return
                summary = await self.process_delivery_retries()
                if summary["processed"] == 0:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Delivery wake-up dispatch failed", exc_info=True)

    async def _delivery_retry_tick(self) -> None:
        if self._reload_lock.locked():
            return
        await self.process_delivery_retries()
        now_mono = time.monotonic()
        if now_mono - self._last_prune_monotonic >= 3600.0:
            self._last_prune_monotonic = now_mono
            try:
                await self.state.prune_old_records()
            except Exception:
                logger.debug("Periodic SQLite retention prune failed", exc_info=True)

    async def refresh_outbox_counts(self) -> dict[str, int]:
        self._outbox_counts = await self.state.count_delivery_outbox()
        return dict(self._outbox_counts)

    async def _purge_finished_deliveries_best_effort(self, keep_recent: int = 100) -> None:
        try:
            await self.state.purge_finished_deliveries(keep_recent=keep_recent)
        except Exception:
            logger.warning("Post-commit delivery outbox purge failed", exc_info=True)

    async def _refresh_outbox_counts_best_effort(self) -> None:
        try:
            await self.refresh_outbox_counts()
        except Exception:
            logger.debug("Post-commit outbox count refresh failed", exc_info=True)

    async def _get_delivery_outbox_item_best_effort(
        self,
        delivery_id: str,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        try:
            return await self.state.get_delivery_outbox_item(delivery_id)
        except Exception:
            logger.warning(
                "Post-commit outbox read-back failed for delivery '%s'",
                delivery_id,
                exc_info=True,
            )
            return fallback

    async def _get_posted_message_best_effort(
        self, destination_id: str, update_key: str
    ) -> tuple[bool, str | None]:
        try:
            return True, await self.state.get_posted_message(destination_id, update_key)
        except Exception:
            logger.warning(
                "Post-commit posted_messages read-back failed (destination=%s, update_key=%s)",
                destination_id,
                update_key,
                exc_info=True,
            )
            return False, None

    @staticmethod
    def _fallback_status_from_receipt(
        receipt: Any, default_status: str
    ) -> str:
        if receipt is None:
            return default_status
        if getattr(receipt, "superseded", False):
            return "dismissed"
        if getattr(receipt, "success", False):
            return "delivered"
        disp = getattr(receipt, "disposition", None)
        if disp == "uncertain":
            return "uncertain"
        if disp == "dead_lettered":
            return "dead_letter"
        if disp == "retry_queued":
            return "pending"
        return default_status

    async def list_delivery_outbox(
        self,
        *,
        statuses: list[str] | None = None,
        route_id: str | None = None,
        campaign_id: str | None = None,
        destination_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        items = await self.state.list_delivery_outbox(
            statuses=statuses,
            route_id=route_id,
            campaign_id=campaign_id,
            destination_id=destination_id,
            limit=limit,
        )
        await self.refresh_outbox_counts()
        return items

    async def process_delivery_retries(
        self,
        *,
        limit: int = 20,
        stale_after_seconds: float = 300.0,
        now_iso: str | None = None,
    ) -> dict[str, int]:
        """Send due outbox rows through the pipeline's single sender in bounded batches."""
        recovered = await self.state.recover_stale_processing_deliveries(
            stale_after_seconds=stale_after_seconds,
            now_iso=now_iso,
            active_delivery_ids=set(self._active_deliveries),
        )
        if recovered:
            logger.warning("Recovered %d stale processing outbox deliveries", recovered)

        summary = {
            "processed": 0,
            "delivered": 0,
            "rescheduled": 0,
            "dead_lettered": 0,
            "superseded": 0,
        }
        first_attempts_only = not self.config.app.delivery_retry_enabled
        max_concurrency = 5
        remaining = max(0, int(limit))
        while remaining > 0:
            due = await self.state.claim_due_deliveries(
                now_iso=now_iso,
                limit=min(remaining, max_concurrency),
                lease_seconds=stale_after_seconds,
                first_attempts_only=first_attempts_only,
            )
            if not due:
                break
            remaining -= len(due)
            receipts = await asyncio.gather(*(self.pipeline.send_claimed(item) for item in due))
            for receipt in receipts:
                summary["processed"] += 1
                if receipt.superseded:
                    summary["superseded"] += 1
                elif receipt.success:
                    summary["delivered"] += 1
                elif receipt.disposition == "dead_lettered":
                    summary["dead_lettered"] += 1
                elif receipt.disposition == "retry_queued":
                    summary["rescheduled"] += 1

        if summary["delivered"] > 0:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        if summary["processed"] > 0 or recovered > 0:
            self.notify_stream_refresh(["status", "deliveries"], reason="delivery_retry")
        return summary

    async def retry_delivery_now(
        self,
        delivery_id: str,
        *,
        lease_seconds: float = 300.0,
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Manually send a ``pending`` or ``dead_letter`` outbox row right now.

        ``uncertain`` rows are never resent automatically: the operator must verify the
        destination and call :meth:`reconcile_delivery` (``resend`` or ``mark_delivered``).
        """
        item, prev_status = await self.state.claim_delivery_for_retry(
            delivery_id,
            lease_seconds=lease_seconds,
            expected_seq=expected_seq,
            expected_status=expected_status,
            expected_lease_generation=expected_lease_generation,
        )
        if prev_status == "stale_conflict":
            return {
                "ok": False,
                "conflict": True,
                "error": "Delivery changed concurrently; refresh and retry",
                "receipt": None,
            }
        if item is None:
            if (
                expected_seq is not None
                or expected_status is not None
                or expected_lease_generation is not None
            ):
                return {
                    "ok": False,
                    "conflict": True,
                    "error": "Delivery changed concurrently; refresh and retry",
                    "receipt": None,
                }
            raise KeyError(f"Unknown delivery '{delivery_id}'")
        if prev_status == "non_retryable":
            return {
                "ok": False,
                "non_retryable": True,
                "error": (
                    "This diagnostic dead-letter record is not retryable; "
                    "fix the template or payload and dismiss it"
                ),
                "item": item,
                "receipt": None,
            }
        if prev_status is None:
            result: dict[str, Any] = {
                "ok": item["status"] == "delivered",
                "item": item,
                "receipt": None,
            }
            if item["status"] == "uncertain":
                result["error"] = (
                    "Delivery outcome is uncertain. Check the destination, then reconcile it "
                    "with 'resend' or 'mark_delivered'."
                )
            return result
        receipt = await self.pipeline.send_claimed(item)
        if receipt.success:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        fallback_item = {
            **item,
            "status": self._fallback_status_from_receipt(receipt, str(item["status"])),
        }
        readback = await self._get_delivery_outbox_item_best_effort(
            delivery_id, fallback=fallback_item
        )
        if (
            readback is None
            or int(readback.get("seq") or 0) != int(item.get("seq") or 0)
            or str(readback.get("campaign_id") or "") != str(item.get("campaign_id") or "")
            or str(readback.get("route_id") or "") != str(item.get("route_id") or "")
        ):
            readback = fallback_item
        return {
            "ok": receipt.success,
            "item": readback,
            "receipt": receipt.model_dump(mode="json"),
        }

    async def reconcile_delivery(
        self,
        delivery_id: str,
        action: str,
        *,
        external_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an ``uncertain`` delivery after the operator checked the destination.

        ``resend`` re-queues and immediately sends it; ``mark_delivered`` records it as sent
        and optionally binds a verified ``external_message_id`` for future ``update_or_create``
        PATCH updates.
        """
        if action not in ("resend", "mark_delivered"):
            raise ValueError("action must be 'resend' or 'mark_delivered'")
        clean_ext_id = validate_external_message_id(external_message_id)
        if clean_ext_id and action != "mark_delivered":
            raise ValueError("external_message_id is only valid when action is 'mark_delivered'")
        existing = await self.state.get_delivery_outbox_item(delivery_id)
        if existing is None:
            raise KeyError(f"Unknown delivery '{delivery_id}'")
        new_status = await self.state.reconcile_uncertain_delivery(
            delivery_id,
            action,
            external_message_id=clean_ext_id,
        )
        if new_status is None:
            await self._refresh_outbox_counts_best_effort()
            return {
                "ok": False,
                "conflict": True,
                "outcome": "conflict",
                "item": existing,
                "error": f"Delivery is '{existing['status']}', not 'uncertain'",
            }
        receipt_obj = None
        receipt: dict[str, Any] | None = None
        if new_status == "pending":
            claimed = await self.state.claim_due_deliveries(delivery_ids=[delivery_id], limit=1)
            if claimed:
                receipt_obj = await self.pipeline.send_claimed(claimed[0])
                receipt = receipt_obj.model_dump(mode="json")
        await self._refresh_outbox_counts_best_effort()
        expected_status = self._fallback_status_from_receipt(receipt_obj, str(new_status))
        fallback_item = {**existing, "status": expected_status}
        item = await self._get_delivery_outbox_item_best_effort(
            delivery_id, fallback=fallback_item
        )
        final_status = str(item["status"]) if item is not None else expected_status

        if final_status == "delivered":
            resp: dict[str, Any] = {
                "ok": True,
                "outcome": "delivered",
                "superseded": False,
                "item": item,
                "receipt": receipt,
            }
            if clean_ext_id:
                target_item = item or existing
                if target_item and target_item.get("update_key"):
                    ok_read, bound = await self._get_posted_message_best_effort(
                        str(target_item["destination_id"]), str(target_item["update_key"])
                    )
                    if ok_read:
                        if bound == clean_ext_id:
                            resp["external_message_id"] = bound
                            resp["external_message_id_bound"] = True
                        else:
                            resp["external_message_id_bound"] = False
                    else:
                        resp["external_message_id_bound"] = None
                else:
                    resp["external_message_id_bound"] = False
            return resp
        if final_status == "dismissed":
            return {
                "ok": True,
                "outcome": "superseded",
                "superseded": True,
                "item": item,
                "receipt": receipt,
            }
        if final_status == "pending" and receipt_obj is None:
            return {
                "ok": True,
                "outcome": "queued",
                "superseded": False,
                "item": item,
                "receipt": None,
            }
        if final_status == "pending":
            return {
                "ok": False,
                "outcome": "retry_queued",
                "superseded": False,
                "error": (
                    (receipt_obj.error if receipt_obj else None)
                    or "Resend failed; delivery re-queued for retry"
                ),
                "item": item,
                "receipt": receipt,
            }
        if final_status == "uncertain":
            return {
                "ok": False,
                "outcome": "uncertain",
                "superseded": False,
                "error": (
                    (receipt_obj.error if receipt_obj else None)
                    or "Delivery outcome remains uncertain"
                ),
                "item": item,
                "receipt": receipt,
            }
        return {
            "ok": False,
            "outcome": final_status,
            "superseded": False,
            "error": (receipt_obj.error if receipt_obj else None) or f"Delivery {final_status}",
            "item": item,
            "receipt": receipt,
        }

    async def dismiss_delivery(
        self,
        delivery_id: str,
        *,
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> bool:
        ok = await self.state.dismiss_delivery(
            delivery_id,
            expected_seq=expected_seq,
            expected_status=expected_status,
            expected_lease_generation=expected_lease_generation,
        )
        if ok:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        if ok:
            self.notify_stream_refresh(["status", "deliveries"], reason="delivery_dismissed")
        return ok

    # --- Actions ---

    async def trigger_route(
        self,
        route_id: str,
        *,
        force: bool = True,
        dry_run: bool = False,
        triggered_by: str | None = None,
        scheduler_override: RouteScheduler | None = None,
        allow_poll: bool = True,
        allowed_targets_override: frozenset[str] | None = None,
    ) -> ExecutionResult:
        scheduler = scheduler_override if scheduler_override is not None else self.scheduler
        res = await scheduler.trigger_route(
            route_id,
            force=force,
            dry_run=dry_run,
            triggered_by=triggered_by,
            allow_poll=allow_poll,
            allowed_targets_override=allowed_targets_override,
        )
        self.notify_stream_refresh(
            ["status", "routes", "history", "deliveries"], reason=f"route:{route_id}"
        )
        return res

    async def _drain_generation_readers(self, *, timeout: float = 30.0) -> None:
        """Wait for active generation leases to finish before tearing down a generation."""
        if self._active_generation_readers <= 0:
            return
        try:
            await asyncio.wait_for(self._readers_drained.wait(), timeout=timeout)
        except TimeoutError as exc:
            logger.error(
                "Timed out waiting for %d active runtime generation reader(s) to drain",
                self._active_generation_readers,
            )
            raise TimeoutError(
                f"Timed out waiting for {self._active_generation_readers} active runtime "
                "generation reader(s) to drain"
            ) from exc

    @contextlib.asynccontextmanager
    async def acquire_runtime_generation(self):
        """Acquire a leased, consistent runtime snapshot guaranteed alive until exit."""
        while True:
            await self.wait_runtime_ready()
            if self._runtime_ready.is_set():
                break
        if self._runtime_degraded:
            raise RuntimeError("Bridge runtime is unavailable after a failed reload")
        snapshot = self._build_runtime_snapshot()
        self._active_generation_readers += 1
        self._readers_drained.clear()
        try:
            yield snapshot
        finally:
            self._active_generation_readers = max(0, self._active_generation_readers - 1)
            if self._active_generation_readers == 0:
                self._readers_drained.set()

    async def wait_runtime_ready(self) -> None:
        """Wait until any in-progress hot reload has finished publishing its runtime."""
        await self._runtime_ready.wait()
        if self._runtime_degraded:
            raise RuntimeError("Bridge runtime is unavailable after a failed reload")

    def _build_runtime_snapshot(
        self,
    ) -> tuple[BridgeConfig, Pipeline, RouteScheduler, TargetRegistry, set[str], Any]:
        cfg = self.config
        pipeline = self.pipeline
        scheduler = self.scheduler
        targets = self.targets
        template_ids = set(self.templates.keys()) | set(cfg.templates.keys())
        dest_formats = dict(self._destination_formats)
        inst_formats = dict(self._instance_destination_formats)

        def _resolve_format(target: str) -> DestinationFormatSpec | None:
            key = (target or "").strip()
            if not key:
                return None
            if key in inst_formats:
                return inst_formats[key]
            dcfg = cfg.destinations.get(key)
            if dcfg is not None:
                return dest_formats.get(dcfg.plugin) or default_destination_format(dcfg.plugin)
            return dest_formats.get(key)

        return cfg, pipeline, scheduler, targets, template_ids, _resolve_format

    def _publish_simulation_snapshot(self) -> None:
        self._published_snapshot = self._build_runtime_snapshot()

    def get_runtime_snapshot(
        self,
    ) -> tuple[BridgeConfig, Pipeline, RouteScheduler, TargetRegistry, set[str], Any]:
        """Capture one cohesive runtime generation for authorization and execution."""
        if not self._runtime_ready.is_set() and self._published_snapshot is not None:
            return self._published_snapshot
        return self._build_runtime_snapshot()

    def get_simulation_snapshot(
        self,
    ) -> tuple[BridgeConfig, Pipeline, TargetRegistry, set[str], Any]:
        """Capture a consistent runtime snapshot for authorization and dry-run simulation."""
        cfg, pipeline, _scheduler, targets, template_ids, fmt_resolver = (
            self.get_runtime_snapshot()
        )
        return cfg, pipeline, targets, template_ids, fmt_resolver

    async def simulate_route(
        self,
        route_id: str,
        events: list[InternalEvent],
        *,
        route_override: RouteEntryConfig | None = None,
        trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN,
        apply_filters: bool = True,
        allowed_targets: set[str] | None = None,
        effective_campaign: tuple[str | None, Any] | None = None,
        run_enrichers: bool = False,
        snapshot: tuple[BridgeConfig, Pipeline, TargetRegistry, set[str], Any] | None = None,
    ) -> dict[str, Any]:
        """Run a step-by-step dry-run simulation of a route against a consistent snapshot."""
        cfg, pipeline, _targets, _tpl_ids, fmt_resolver = (
            snapshot if snapshot is not None else self.get_simulation_snapshot()
        )
        route = route_override if route_override is not None else cfg.routes.get(route_id)
        if route is None:
            raise KeyError(f"Unknown route '{route_id}'")
        return await pipeline.simulate(
            route_id,
            route,
            events,
            trigger_mode=trigger_mode,
            apply_filters=apply_filters,
            format_spec_resolver=fmt_resolver,
            allowed_targets=allowed_targets,
            effective_campaign=effective_campaign,
            run_enrichers=run_enrichers,
        )

    def pause_campaign(self, campaign_id: str) -> list[str]:
        camp = self.config.campaigns.get(campaign_id)
        if camp is None:
            raise KeyError(f"Unknown campaign '{campaign_id}'")
        paused: list[str] = []
        for rid in camp.routes:
            if self.scheduler.pause_route(rid):
                paused.append(rid)
        return paused

    def resume_campaign(self, campaign_id: str) -> list[str]:
        camp = self.config.campaigns.get(campaign_id)
        if camp is None:
            raise KeyError(f"Unknown campaign '{campaign_id}'")
        resumed: list[str] = []
        for rid in camp.routes:
            if self.scheduler.resume_route(rid):
                resumed.append(rid)
        return resumed

    async def trigger_campaign(
        self,
        campaign_id: str,
        *,
        force: bool = True,
        dry_run: bool = False,
        triggered_by: str | None = None,
        cfg_override: BridgeConfig | None = None,
        scheduler_override: RouteScheduler | None = None,
        allow_poll_by_route: dict[str, bool] | None = None,
        allowed_targets_by_route: dict[str, frozenset[str]] | None = None,
    ) -> list[ExecutionResult]:
        cfg = cfg_override if cfg_override is not None else self.config
        scheduler = scheduler_override if scheduler_override is not None else self.scheduler
        camp = cfg.campaigns.get(campaign_id)
        if camp is None:
            raise KeyError(f"Unknown campaign '{campaign_id}'")
        results: list[ExecutionResult] = []
        for rid in camp.routes:
            if rid in cfg.routes:
                allow_poll = (
                    allow_poll_by_route.get(rid, True)
                    if allow_poll_by_route is not None
                    else True
                )
                allowed_targets_override = (
                    allowed_targets_by_route.get(rid)
                    if allowed_targets_by_route is not None
                    else None
                )
                results.append(
                    await scheduler.trigger_route(
                        rid,
                        force=force,
                        dry_run=dry_run,
                        triggered_by=triggered_by,
                        allow_poll=allow_poll,
                        allowed_targets_override=allowed_targets_override,
                    )
                )
        return results

    async def fire_timer(self, timer_id: str) -> bool:
        ok = await self.timers.fire_now(timer_id)
        if ok:
            self.notify_stream_refresh(["status", "timers", "history"], reason=f"timer:{timer_id}")
        return ok

    def pause_route(self, route_id: str) -> bool:
        ok = self.scheduler.pause_route(route_id)
        if ok:
            self.notify_stream_refresh(["routes"], reason=f"pause:{route_id}")
        return ok

    def resume_route(self, route_id: str) -> bool:
        ok = self.scheduler.resume_route(route_id)
        if ok:
            self.notify_stream_refresh(["routes"], reason=f"resume:{route_id}")
        return ok

    def ingest_handshake(
        self, source_type: str | None, token: str
    ) -> dict[str, Any]:
        """Authenticate an ingest client and issue an ephemeral HMAC-SHA256 session key."""
        target = self.targets.find_by_ingest_token(source_type, token)
        if target is None:
            raise PermissionError("Invalid ingest token or unknown target")
        session = self.session_keys.issue_ingest_session(target.target_id, target.plugin)
        return {
            "ok": True,
            "protocol_version": 1,
            "session_id": session.session_id,
            "session_key": session.session_key,
            "webhook_secret": encode_standard_webhook_secret(session.session_key),
            "expires_at": int(session.expires_at),
            "target_id": target.target_id,
            "source": target.plugin,
            "signature_algorithm": "HMAC-SHA256",
        }

    async def ingest_signed_events(
        self,
        *,
        session_id: str,
        raw_body: bytes,
        payload: dict[str, Any] | None = None,
        timestamp_str: str = "",
        nonce: str = "",
        signature: str = "",
        webhook_id: str = "",
        webhook_timestamp: str = "",
        webhook_signature: str = "",
        cloudevents: list[InternalEvent] | None = None,
    ) -> dict[str, Any]:
        """Verify signed session headers (EDBridge or Standard Webhooks v1) and ingest."""
        if webhook_signature:
            session = self.session_keys.verify_standard_webhook_request(
                session_id=session_id,
                webhook_id=webhook_id,
                webhook_timestamp=webhook_timestamp,
                webhook_signature=webhook_signature,
                raw_body=raw_body,
            )
        else:
            session = self.session_keys.verify_ingest_request(
                session_id=session_id,
                timestamp_str=timestamp_str,
                nonce=nonce,
                signature=signature,
                raw_body=raw_body,
            )
        target = self.targets.get(session.target_id)
        if target is None or not target.enabled:
            raise SignalSecurityError("Target for ingest session is missing or disabled")
        if cloudevents is not None:
            return await self._dispatch_cloudevents(cloudevents, target=target)
        ingestor = self.registry.ingestors.get(session.source_type)
        if ingestor is None:
            raise KeyError(f"No ingestor registered for source '{session.source_type}'")
        return await ingestor.ingest(payload or {}, target=target)

    async def ingest_cloudevents(
        self, *, source_type: str | None, token: str, events: list[InternalEvent]
    ) -> dict[str, Any]:
        """Accept native CNCF CloudEvents 1.0 over Bearer auth (unless signed session required)."""
        target = self.targets.find_by_ingest_token(source_type, token)
        if target is None:
            raise PermissionError("Invalid ingest token or unknown target")
        if target.settings.get("require_signed_session"):
            raise SignalSecurityError(
                "Target requires a signed ingest session (POST /api/v1/ingest/handshake)"
            )
        return await self._dispatch_cloudevents(events, target=target)

    async def _dispatch_cloudevents(
        self, events: list[InternalEvent], *, target: Target
    ) -> dict[str, Any]:
        ingestor = self.registry.ingestors.get(target.plugin)
        if ingestor is not None:
            return await ingestor.ingest(
                {
                    "specversion": "1.0",
                    "source": target.plugin,
                    "events": [ev.model_dump(mode="json") for ev in events],
                },
                target=target,
            )
        published = 0
        for ev in events:
            bound = ev.model_copy(
                update={"target_id": target.target_id, "source_id": target.plugin}
            )
            if self._host_bus_session is not None:
                bound = self.session_keys.sign_event(self._host_bus_session, bound)
            await self.bus.publish(bound)
            published += 1
        return {
            "ok": True,
            "specversion": "1.0",
            "target_id": target.target_id,
            "accepted": published,
        }

    async def ingest_events(
        self, source_type: str, token: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Forward an external event batch to the plugin ingestor claiming source_type."""
        target = self.targets.find_by_ingest_token(source_type, token)
        if target is None:
            raise PermissionError("Invalid ingest token or unknown target")
        if target.settings.get("require_signed_session"):
            raise SignalSecurityError(
                "Target requires a signed ingest session (POST /api/v1/ingest/handshake)"
            )
        ingestor = self.registry.ingestors.get(source_type)
        if ingestor is None:
            raise KeyError(f"No ingestor registered for source '{source_type}'")
        return await ingestor.ingest(payload, target=target)

    async def check_health(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        all_ok = True
        for pid, plugin in self.registry.plugins.items():
            try:
                res = await plugin.health_check()
                results[pid] = res
                if not res.get("ok", False):
                    all_ok = False
            except Exception as exc:
                results[pid] = {"ok": False, "error": str(exc)}
                all_ok = False
        return {"ok": all_ok, "plugins": results}
