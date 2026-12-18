"""Route scheduler supporting event-driven (with debounce), timed, and manual modes."""

from __future__ import annotations

import logging
from typing import Any

from edbridge.core.bus import EventBus
from edbridge.core.config import RouteEntryConfig
from edbridge.core.events import ExecutionResult, InternalEvent, TriggerMode
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore
from edbridge.core.targets import TargetRegistry
from edbridge.core.timers import TimerService

logger = logging.getLogger(__name__)

_SCHEDULER_OWNER = "core.scheduler"


class RouteScheduler:
    """Connects EventBus and Core TimerService to Pipeline execution for each route."""

    def __init__(
        self,
        routes: dict[str, RouteEntryConfig],
        bus: EventBus,
        timers: TimerService,
        pipeline: Pipeline,
        registry: PluginRegistry,
        targets: TargetRegistry,
        state: StateStore,
    ) -> None:
        self._routes = routes
        self._bus = bus
        self._timers = timers
        self._pipeline = pipeline
        self._registry = registry
        self._targets = targets
        self._state = state
        self._paused: set[str] = set()
        self._route_timers: dict[str, str] = {}
        self._debounce_timers: dict[str, str] = {}
        self._sub_ids: list[str] = []

    async def start(self) -> None:
        for route_id, route in self._routes.items():
            if not route.enabled:
                continue
            if route.mode == "event_driven":
                self._wire_event_route(route_id, route)
            elif route.mode == "timed":
                if route.action == "digest":
                    self._wire_digest_buffer(route_id, route)
                self._wire_timed_route(route_id, route)

    async def stop(self) -> None:
        for sub_id in self._sub_ids:
            self._bus.unsubscribe(sub_id)
        self._sub_ids.clear()
        self._timers.cancel_owner(_SCHEDULER_OWNER)
        self._route_timers.clear()
        self._debounce_timers.clear()

    def _wire_event_route(self, route_id: str, route: RouteEntryConfig) -> None:
        async def _on_event(event: InternalEvent) -> None:
            if route_id in self._paused:
                return
            if not self._pipeline.matches_event(route, event):
                return
            if route.debounce_seconds > 0:
                await self._state.buffer_event(route_id, event.model_dump_json())
                prev_timer = self._debounce_timers.get(route_id)
                if prev_timer:
                    self._timers.cancel(prev_timer)

                async def _flush() -> None:
                    self._debounce_timers.pop(route_id, None)
                    await self._flush_buffer(route_id, route, TriggerMode.EVENT_DRIVEN)

                self._debounce_timers[route_id] = self._timers.spawn_oneshot(
                    _SCHEDULER_OWNER,
                    f"debounce:{route_id}",
                    _flush,
                    delay_seconds=route.debounce_seconds,
                    metadata={"route_id": route_id, "kind": "debounce"},
                )
            elif route.poll_targets:
                polled = await self._poll_targets(route.poll_targets, force=True)
                await self._pipeline.execute(
                    route_id,
                    route,
                    polled,
                    trigger_mode=TriggerMode.EVENT_DRIVEN,
                    apply_filters=False,
                )
            else:
                await self._pipeline.execute(
                    route_id,
                    route,
                    [event],
                    trigger_mode=TriggerMode.EVENT_DRIVEN,
                    apply_filters=False,
                )

        patterns = route.filters.event_types or ["*"]
        for pattern in patterns:
            self._sub_ids.append(self._bus.subscribe(pattern, _on_event, owner_id=_SCHEDULER_OWNER))

    def _wire_digest_buffer(self, route_id: str, route: RouteEntryConfig) -> None:
        async def _buffer(event: InternalEvent) -> None:
            if route_id in self._paused:
                return
            if not self._pipeline.matches_event(route, event):
                return
            await self._state.buffer_event(route_id, event.model_dump_json())

        patterns = route.filters.event_types or ["*"]
        for pattern in patterns:
            self._sub_ids.append(self._bus.subscribe(pattern, _buffer, owner_id=_SCHEDULER_OWNER))

    def _wire_timed_route(self, route_id: str, route: RouteEntryConfig) -> None:
        async def _on_tick() -> None:
            if route_id in self._paused:
                return
            await self._execute_timed(route_id, route, force=not route.only_if_changed)

        if route.cron:
            tid = self._timers.spawn_cron(
                _SCHEDULER_OWNER,
                f"route:{route_id}",
                route.cron,
                _on_tick,
                tz_name=route.timezone,
                metadata={"route_id": route_id},
            )
        elif route.interval_seconds is not None:
            tid = self._timers.spawn_interval(
                _SCHEDULER_OWNER,
                f"route:{route_id}",
                route.interval_seconds,
                _on_tick,
                metadata={"route_id": route_id},
            )
        else:
            return
        self._route_timers[route_id] = tid

    async def _execute_timed(
        self,
        route_id: str,
        route: RouteEntryConfig,
        *,
        force: bool,
        trigger_mode: TriggerMode = TriggerMode.TIMED,
        dry_run: bool = False,
        triggered_by: str | None = None,
    ) -> ExecutionResult:
        if route.action == "digest":
            return await self._flush_buffer(
                route_id, route, trigger_mode, dry_run=dry_run, triggered_by=triggered_by
            )
        target_ids = route.poll_targets or route.targets
        events = await self._poll_targets(target_ids, force=force)
        return await self._pipeline.execute(
            route_id,
            route,
            events,
            trigger_mode=trigger_mode,
            dry_run=dry_run,
            apply_filters=False,
            triggered_by=triggered_by,
        )

    async def _flush_buffer(
        self,
        route_id: str,
        route: RouteEntryConfig,
        trigger_mode: TriggerMode,
        *,
        dry_run: bool = False,
        triggered_by: str | None = None,
    ) -> ExecutionResult:
        raw_items = await self._state.drain_buffered_events(route_id)
        events = [InternalEvent.model_validate_json(item) for item in raw_items]
        return await self._pipeline.execute(
            route_id,
            route,
            events,
            trigger_mode=trigger_mode,
            dry_run=dry_run,
            apply_filters=False,
            triggered_by=triggered_by,
        )

    async def _poll_targets(self, target_ids: list[str], *, force: bool) -> list[InternalEvent]:
        collected: list[InternalEvent] = []
        for tid in target_ids:
            target = self._targets.get(tid)
            if target is None or not target.enabled:
                continue
            poller = self._registry.pollers.get(target.plugin)
            if poller is None:
                logger.debug("Target '%s' (%s) has no registered poller", tid, target.plugin)
                continue
            try:
                polled = await poller.poll(target, force=force)
                collected.extend(polled)
            except Exception:
                logger.exception("Poller failed for target '%s'", tid)
        return collected

    async def trigger_route(
        self,
        route_id: str,
        *,
        force: bool = True,
        dry_run: bool = False,
        triggered_by: str | None = None,
    ) -> ExecutionResult:
        route = self._routes.get(route_id)
        if route is None:
            raise KeyError(f"Unknown route '{route_id}'")

        # If there is a pending debounce buffer, flush it; otherwise poll targets
        if route.mode == "timed" or route.mode == "manual":
            return await self._execute_timed(
                route_id,
                route,
                force=force,
                trigger_mode=TriggerMode.MANUAL,
                dry_run=dry_run,
                triggered_by=triggered_by,
            )

        buffered = await self._state.count_buffered_events(route_id)
        if buffered > 0:
            prev_timer = self._debounce_timers.pop(route_id, None)
            if prev_timer:
                self._timers.cancel(prev_timer)
            return await self._flush_buffer(
                route_id, route, TriggerMode.MANUAL, dry_run=dry_run, triggered_by=triggered_by
            )

        target_ids = route.poll_targets or route.targets
        events = await self._poll_targets(target_ids, force=force)
        return await self._pipeline.execute(
            route_id,
            route,
            events,
            trigger_mode=TriggerMode.MANUAL,
            dry_run=dry_run,
            apply_filters=False,
            triggered_by=triggered_by,
        )

    def pause_route(self, route_id: str) -> bool:
        if route_id not in self._routes:
            return False
        self._paused.add(route_id)
        return True

    def resume_route(self, route_id: str) -> bool:
        if route_id not in self._routes:
            return False
        self._paused.discard(route_id)
        return True

    def list_routes(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for route_id, route in self._routes.items():
            result.append(
                {
                    "route_id": route_id,
                    "mode": route.mode,
                    "action": route.action,
                    "enabled": route.enabled,
                    "paused": route_id in self._paused,
                    "cron": route.cron,
                    "interval_seconds": route.interval_seconds,
                    "debounce_seconds": route.debounce_seconds,
                    "targets": route.targets,
                    "destinations": route.destinations,
                    "destination_groups": route.destination_groups,
                    "campaign_id": route.campaign_id,
                    "formatter": route.formatter,
                    "post_mode": route.post_mode,
                    "timer_id": self._route_timers.get(route_id),
                }
            )
        return result
