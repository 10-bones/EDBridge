"""BridgeApp: single Application Control Facade shared by all Access Interfaces."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from edbridge import __version__
from edbridge.core.api_analyzer import analyze_target_url
from edbridge.core.auth import AuthService
from edbridge.core.bus import EventBus
from edbridge.core.config import BridgeConfig
from edbridge.core.config_manager import ConfigManager
from edbridge.core.events import ExecutionResult
from edbridge.core.extensions import ExtensionManifest, ExtensionRegistry
from edbridge.core.interfaces import PLUGIN_API_VERSION, AccessInterface, BridgePlugin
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
    discover_directory_plugins,
    discover_entrypoint_plugins,
)
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.state import StateStore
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
        extensions: list[ExtensionManifest] | None = None,
        interfaces: list[AccessInterface] | None = None,
        discover_entrypoints: bool = False,
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.config_manager = ConfigManager(config_path) if config_path is not None else None
        self.state = StateStore(config.app.database_path)
        self.auth = AuthService(self.state)
        self.bus = EventBus()
        self.timers = TimerService()
        self.targets = TargetRegistry()
        self.registry = PluginRegistry()
        self.extensions = ExtensionRegistry(extensions)
        self.templates: dict[str, ReportTemplate] = {}
        self.pipeline = Pipeline(
            self.registry,
            self.targets,
            config.destinations,
            self.state,
            destination_groups=config.destination_groups,
            campaigns=config.campaigns,
        )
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
        self._plugin_factories = [type(p) for p in self._plugin_instances]
        self._external_plugin_ids: set[str] = set()
        self._interfaces: list[AccessInterface] = list(interfaces or [])
        self._discover_entrypoints = discover_entrypoints
        self._started_at: float | None = None
        self._running = False

    def add_plugin(self, plugin: BridgePlugin) -> None:
        self._plugin_instances.append(plugin)

    def add_interface(self, interface: AccessInterface) -> None:
        self._interfaces.append(interface)

    async def startup(self, *, start_sources: bool = True, start_interfaces: bool = True) -> None:
        if self._running:
            return
        await self.state.initialize()
        await self.bus.start()

        # Register configured targets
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

        # Discover optional external & drop-in directory plugins
        if self._discover_entrypoints:
            existing_ids = {p.plugin_id for p in self._plugin_instances}
            for cls in discover_entrypoint_plugins():
                instance = cls()
                if instance.plugin_id not in existing_ids:
                    self._plugin_instances.append(instance)
                    self._plugin_factories.append(cls)
                    self._external_plugin_ids.add(instance.plugin_id)
                    existing_ids.add(instance.plugin_id)
            pdir = Path(self.config.app.plugins_dir)
            if self.config_path is not None and not pdir.is_absolute():
                pdir = self.config_path.parent / pdir
            for cls in discover_directory_plugins(pdir):
                instance = cls()
                if instance.plugin_id not in existing_ids:
                    self._plugin_instances.append(instance)
                    self._plugin_factories.append(cls)
                    self._external_plugin_ids.add(instance.plugin_id)
                    existing_ids.add(instance.plugin_id)
            ext_dir = (
                self.config_path.parent / "extensions"
                if self.config_path is not None
                else Path("extensions")
            )
            self.extensions.load_directory(ext_dir)

        # Initialize & register enabled plugins
        for plugin in self._plugin_instances:
            pcfg = self.config.plugins.get(plugin.plugin_id)
            if pcfg is not None and not pcfg.enabled:
                continue
            perms = (
                pcfg.permissions
                if (pcfg and pcfg.permissions is not None)
                else list(plugin.default_permissions)
            )
            guard = PermissionGuard(plugin.plugin_id, perms)
            ctx = PluginContext(
                plugin_id=plugin.plugin_id,
                settings=dict(pcfg.settings) if pcfg else {},
                guard=guard,
                state=ScopedState(guard, self.state),
                bus=ScopedEventBus(guard, self.bus),
                timers=ScopedTimers(guard, self.timers),
                logger=logging.getLogger(f"edbridge.plugins.{plugin.plugin_id}"),
                targets=self.targets,
            )
            await plugin.initialize(ctx)
            self.registry.register_plugin_with_alignment(
                plugin,
                granted_permissions=set(perms),
                settings=ctx.settings,
                require_manifest=plugin.plugin_id in self._external_plugin_ids,
            )

        self.registry.validate_all_alignments()
        self._register_default_targets()

        # Register declarative ReportTemplates as formatters
        self._load_templates()

        if start_sources:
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
            await self.scheduler.start()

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

    def get_sources_overview(self) -> dict[str, Any]:
        """Return readiness summary for every enabled data plugin plus active ED session info."""
        plugins_out: list[dict[str, Any]] = []
        all_targets = self.targets.list_all()
        for pid, plugin in self.registry.plugins.items():
            st = plugin.data_source_status()
            if st is None:
                continue
            manifest = self.registry.manifests.get(pid) or plugin.get_manifest()
            prefix = f"{pid}."
            owned = [t for t in all_targets if t.plugin.startswith(prefix)]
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
            try:
                tpl = ReportTemplate.model_validate({**raw, "template_id": tid})
                self.templates[tid] = tpl
                self.registry.register_formatter(tid, TemplateFormatter(tpl))
            except Exception:
                logger.exception("Failed to load report template '%s'", tid)

    async def reload(self, new_config: BridgeConfig) -> None:
        """Hot-reload targets, plugins, templates, and routes without stopping HTTP/SQLite."""
        await self.scheduler.stop()
        for plugin in reversed(list(self.registry.plugins.values())):
            try:
                await plugin.stop()
            except Exception:
                logger.exception("Error stopping plugin '%s' during reload", plugin.plugin_id)
            self.timers.cancel_owner(plugin.plugin_id)
            self.bus.unsubscribe_owner(plugin.plugin_id)

        self.config = new_config
        self.targets = TargetRegistry()
        self.registry = PluginRegistry()
        self.pipeline = Pipeline(
            self.registry,
            self.targets,
            new_config.destinations,
            self.state,
            destination_groups=new_config.destination_groups,
            campaigns=new_config.campaigns,
        )
        self.scheduler = RouteScheduler(
            new_config.routes,
            self.bus,
            self.timers,
            self.pipeline,
            self.registry,
            self.targets,
            self.state,
        )
        for target_id, tcfg in new_config.targets.items():
            self.targets.register(
                Target(
                    target_id=target_id,
                    plugin=tcfg.plugin,
                    enabled=tcfg.enabled,
                    tags=list(tcfg.tags),
                    settings=dict(tcfg.settings),
                )
            )
        self._plugin_instances = [cls() for cls in self._plugin_factories]
        for plugin in self._plugin_instances:
            pcfg = new_config.plugins.get(plugin.plugin_id)
            if pcfg is not None and not pcfg.enabled:
                continue
            perms = (
                pcfg.permissions
                if (pcfg and pcfg.permissions is not None)
                else list(plugin.default_permissions)
            )
            guard = PermissionGuard(plugin.plugin_id, perms)
            ctx = PluginContext(
                plugin_id=plugin.plugin_id,
                settings=dict(pcfg.settings) if pcfg else {},
                guard=guard,
                state=ScopedState(guard, self.state),
                bus=ScopedEventBus(guard, self.bus),
                timers=ScopedTimers(guard, self.timers),
                logger=logging.getLogger(f"edbridge.plugins.{plugin.plugin_id}"),
                targets=self.targets,
            )
            await plugin.initialize(ctx)
            self.registry.register_plugin_with_alignment(
                plugin,
                granted_permissions=set(perms),
                settings=ctx.settings,
                require_manifest=plugin.plugin_id in self._external_plugin_ids,
            )

        self.registry.validate_all_alignments()
        self._register_default_targets()

        self._load_templates()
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
        await self.scheduler.start()
        logger.info("ED-Bridge configuration hot-reloaded")

    async def needs_setup(self) -> bool:
        if self.config.interfaces.http.auth_mode == "remote":
            return not await self.auth.has_any_admin()
        return False

    def get_schema_catalog(self) -> dict[str, Any]:
        from edbridge.core.auth import ALL_CAMPAIGN_PERMISSIONS, PERMISSION_PRESETS
        from edbridge.core.events import DestinationCategory

        return {
            "plugin_api_version": PLUGIN_API_VERSION,
            "plugins": self.registry.summary(),
            "config_schemas": self.registry.config_schemas(),
            "type_catalog": self.registry.types.export_catalog(),
            "formatters": self.registry.list_formatters(),
            "enrichers": self.registry.list_enrichers(),
            "pollers": sorted(self.registry.pollers.keys()),
            "sink_types": self.registry.list_sink_types(),
            "destination_categories": [c.value for c in DestinationCategory],
            "destination_groups": {
                k: v.model_dump(mode="json") for k, v in self.config.destination_groups.items()
            },
            "campaigns": self.list_campaigns(),
            "all_permissions": ALL_CAMPAIGN_PERMISSIONS,
            "permission_presets": PERMISSION_PRESETS,
            "templates": {k: v.model_dump(mode="json") for k, v in self.templates.items()},
        }

    def get_event_samples(self, event_type: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return self.bus.get_samples(event_type)

    async def shutdown(self) -> None:
        if not self._running:
            return
        self._running = False
        for iface in reversed(self._interfaces):
            try:
                await iface.stop()
            except Exception:
                logger.exception("Error stopping interface '%s'", iface.interface_id)
            self.timers.cancel_owner(f"interface.{iface.interface_id}")

        await self.scheduler.stop()

        for plugin in reversed(list(self.registry.plugins.values())):
            try:
                await plugin.stop()
            except Exception:
                logger.exception("Error stopping plugin '%s'", plugin.plugin_id)
            self.timers.cancel_owner(plugin.plugin_id)
            self.bus.unsubscribe_owner(plugin.plugin_id)

        await self.timers.stop_all()
        await self.bus.stop()
        await self.state.close()
        logger.info("ED-Bridge stopped")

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
        }

    def list_plugins(self) -> list[dict[str, Any]]:
        return self.registry.summary()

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
        )

    def list_timers(self) -> list[dict[str, Any]]:
        return self.timers.list_timers()

    async def get_run_history(
        self, limit: int = 50, route_id: str | None = None
    ) -> list[dict[str, Any]]:
        return await self.state.get_run_history(limit=limit, route_id=route_id)

    # --- Actions ---

    async def trigger_route(
        self,
        route_id: str,
        *,
        force: bool = True,
        dry_run: bool = False,
        triggered_by: str | None = None,
    ) -> ExecutionResult:
        return await self.scheduler.trigger_route(
            route_id, force=force, dry_run=dry_run, triggered_by=triggered_by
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
    ) -> list[ExecutionResult]:
        camp = self.config.campaigns.get(campaign_id)
        if camp is None:
            raise KeyError(f"Unknown campaign '{campaign_id}'")
        results: list[ExecutionResult] = []
        for rid in camp.routes:
            if rid in self.config.routes:
                results.append(
                    await self.scheduler.trigger_route(
                        rid, force=force, dry_run=dry_run, triggered_by=triggered_by
                    )
                )
        return results

    async def fire_timer(self, timer_id: str) -> bool:
        return await self.timers.fire_now(timer_id)

    def pause_route(self, route_id: str) -> bool:
        return self.scheduler.pause_route(route_id)

    def resume_route(self, route_id: str) -> bool:
        return self.scheduler.resume_route(route_id)

    async def ingest_events(
        self, source_type: str, token: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Forward an external event batch to the plugin ingestor claiming source_type."""
        target = self.targets.find_by_ingest_token(source_type, token)
        if target is None:
            raise PermissionError("Invalid ingest token or unknown target")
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
