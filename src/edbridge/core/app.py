"""BridgeApp: single Application Control Facade shared by all Access Interfaces."""

from __future__ import annotations

import logging
import time
from typing import Any

from edbridge import __version__
from edbridge.core.bus import EventBus
from edbridge.core.config import BridgeConfig
from edbridge.core.events import ExecutionResult
from edbridge.core.interfaces import AccessInterface, BridgePlugin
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
from edbridge.core.registry import PluginRegistry, discover_entrypoint_plugins
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.timers import TimerService

logger = logging.getLogger(__name__)


class BridgeApp:
    """Orchestrates lifecycle and exposes the control contract to Access Interfaces."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        plugins: list[BridgePlugin] | None = None,
        interfaces: list[AccessInterface] | None = None,
        discover_entrypoints: bool = False,
    ) -> None:
        self.config = config
        self.state = StateStore(config.app.database_path)
        self.bus = EventBus()
        self.timers = TimerService()
        self.targets = TargetRegistry()
        self.registry = PluginRegistry()
        self.pipeline = Pipeline(self.registry, self.targets, config.destinations, self.state)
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

        # Discover optional external plugins
        if self._discover_entrypoints:
            existing_ids = {p.plugin_id for p in self._plugin_instances}
            for cls in discover_entrypoint_plugins():
                instance = cls()
                if instance.plugin_id not in existing_ids:
                    self._plugin_instances.append(instance)
                    existing_ids.add(instance.plugin_id)

        # Initialize & register enabled plugins
        for plugin in self._plugin_instances:
            pcfg = self.config.plugins.get(plugin.plugin_id)
            if pcfg is not None and not pcfg.enabled:
                continue
            perms = pcfg.permissions if (pcfg and pcfg.permissions is not None) else list(
                plugin.default_permissions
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
            plugin.register(self.registry)
            self.registry.register_plugin(plugin)

        if start_sources:
            for plugin in self.registry.plugins.values():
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
            "running": self._running,
            "uptime_seconds": round(uptime, 2),
            "plugins": len(self.registry.plugins),
            "targets": len(self.targets.list_all(enabled_only=True)),
            "routes": len(self.config.routes),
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
            }
            for t in self.targets.list_all()
        ]

    def list_routes(self) -> list[dict[str, Any]]:
        return self.scheduler.list_routes()

    def list_timers(self) -> list[dict[str, Any]]:
        return self.timers.list_timers()

    async def get_run_history(
        self, limit: int = 50, route_id: str | None = None
    ) -> list[dict[str, Any]]:
        return await self.state.get_run_history(limit=limit, route_id=route_id)

    # --- Actions ---

    async def trigger_route(
        self, route_id: str, *, force: bool = True, dry_run: bool = False
    ) -> ExecutionResult:
        return await self.scheduler.trigger_route(route_id, force=force, dry_run=dry_run)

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
