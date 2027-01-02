"""BridgeApp: single Application Control Facade shared by all Access Interfaces."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from edbridge import __version__
from edbridge.ai.orchestrator import AiOrchestrator
from edbridge.core.api_analyzer import analyze_target_url
from edbridge.core.app_deliveries import AppDeliveriesMixin
from edbridge.core.app_packs import AppPacksMixin
from edbridge.core.app_plugins import AppPluginsMixin
from edbridge.core.app_updates import AppUpdatesMixin
from edbridge.core.audit import SecurityAuditLogger
from edbridge.core.auth import (
    AuthService,
    validate_http_deployment_security,
)
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    BridgeConfig,
    RouteEntryConfig,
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
    PackRegistry,
)
from edbridge.core.permissions import (
    InterfaceContext,
    Permission,
    PermissionGuard,
    ScopedTimers,
)
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import (
    PluginRegistry,
    discover_directory_plugin_files,
    discover_entrypoint_plugins,
    load_plugin_classes_from_file,
)
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.security import (
    BusSession,
    RegistrySigner,
    SessionKeyManager,
    SignalSecurityError,
    encode_standard_webhook_secret,
    resolve_registry_signer,
)
from edbridge.core.state import StateStore, _run_cleanup_shielded
from edbridge.core.stream import StreamHub
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.templates import ReportTemplate, TemplateFormatter
from edbridge.core.timers import TimerService

logger = logging.getLogger(__name__)


class BridgeApp(AppPacksMixin, AppUpdatesMixin, AppPluginsMixin, AppDeliveriesMixin):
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
        self.audit = SecurityAuditLogger(self._resolve_audit_log_path(config))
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

    def _resolve_audit_log_path(self, cfg: BridgeConfig) -> Path | None:
        raw = (cfg.app.security_audit_log_path or "").strip()
        if not raw:
            return None
        resolved = Path(raw)
        if not resolved.is_absolute() and self.config_path is not None:
            resolved = self.config_path.parent / resolved
        return resolved

    def _on_pipeline_execution_finished(self, result: ExecutionResult) -> None:
        for receipt in result.receipts:
            if receipt.success:
                self.audit.record_delivery_outcome("delivered")
            elif receipt.disposition == "uncertain":
                self.audit.record_delivery_outcome("uncertain")
            else:
                self.audit.record_delivery_outcome("failed")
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
                        proxy_sso_admin_configured=new_config.has_configured_proxy_sso_admin(),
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
            old_http = self.config.interfaces.http
            new_http = new_config.interfaces.http
            new_api_token = new_http.api_token or ""
            if new_api_token != old_api_token:
                self.stream_hub.close_user("api-token")
            if new_http.auth_mode != old_auth_mode:
                self.stream_hub.close_user("local-admin")
            if (
                old_http.trusted_proxies != new_http.trusted_proxies
                or old_http.trusted_proxy_auth_enabled != new_http.trusted_proxy_auth_enabled
                or old_http.trusted_proxy_user_header != new_http.trusted_proxy_user_header
                or old_http.trusted_proxy_groups_header != new_http.trusted_proxy_groups_header
                or old_http.trusted_proxy_admin_groups != new_http.trusted_proxy_admin_groups
                or old_http.trusted_proxy_operator_groups != new_http.trusted_proxy_operator_groups
                or old_http.trusted_proxy_default_role != new_http.trusted_proxy_default_role
            ):
                self.stream_hub.close_auth_source("proxy")
                self.stream_hub.close_user_prefix("proxy:")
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
            self.audit.configure(self._resolve_audit_log_path(new_config))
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
            if self.config.has_configured_proxy_sso_admin():
                return False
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
        self.audit.close()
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
