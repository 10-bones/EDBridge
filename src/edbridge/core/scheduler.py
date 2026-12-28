"""Route scheduler supporting event-driven (with debounce), timed, and manual modes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from collections.abc import Collection
from typing import Any

from pydantic import ValidationError

from edbridge.core.bus import EventBus
from edbridge.core.config import CampaignConfig, RouteEntryConfig
from edbridge.core.events import ExecutionResult, InternalEvent, TriggerMode
from edbridge.core.pipeline import Pipeline, _sanitize_error_text
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore
from edbridge.core.targets import TargetRegistry
from edbridge.core.templates import MAX_TEMPLATE_BATCH_MESSAGES
from edbridge.core.timers import TimerService

logger = logging.getLogger(__name__)

_SCHEDULER_OWNER = "core.scheduler"


def compute_route_binding_fingerprint(
    route_id: str,
    route: RouteEntryConfig,
    camp_id: str | None,
    camp: CampaignConfig | None,
) -> str:
    """Deterministic fingerprint of a route's ownership, effective targets, and filter rules."""
    route_bound = (
        set(route.targets) | set(route.poll_targets)
        if (route.targets or route.poll_targets)
        else None
    )
    if route_bound is not None:
        effective_targets = (
            sorted(route_bound & set(camp.targets))
            if camp is not None
            else sorted(route_bound)
        )
    else:
        effective_targets = sorted(set(camp.targets)) if camp is not None else None
    allow_targetless = route_bound is None and (camp is None or not camp.targets)
    payload = {
        "route_id": route_id,
        "campaign_id": camp_id,
        "effective_targets": effective_targets,
        "allow_targetless": allow_targetless,
        "mode": route.mode,
        "action": route.action,
        "filters": route.filters.model_dump(mode="json"),
        "custom_filters": list(route.custom_filters),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _summarize_validation_error(exc: Exception) -> str:
    """Format validation diagnostics without embedding raw potentially sensitive JSON input."""
    if isinstance(exc, ValidationError):
        parts: list[str] = []
        for err in exc.errors(include_url=False, include_input=False)[:5]:
            loc = ".".join(str(p) for p in err.get("loc", ())) or "event"
            msg = str(err.get("msg") or err.get("type") or "invalid")
            parts.append(f"{loc}: {msg}")
        return _sanitize_error_text("; ".join(parts) or "ValidationError")
    if isinstance(exc, json.JSONDecodeError):
        return _sanitize_error_text(
            f"Invalid JSON at line {exc.lineno} column {exc.colno}: {exc.msg}"
        )
    return _sanitize_error_text(type(exc).__name__)


def compute_v6_route_binding_fingerprint(
    route_id: str,
    route: RouteEntryConfig,
    camp_id: str | None,
    camp: CampaignConfig | None,
) -> str:
    """Wave-6 (38ed6e4) fingerprint formula accepted for unchanged routes on upgrade."""
    if route.targets:
        effective_targets = (
            sorted(set(route.targets) & set(camp.targets))
            if camp is not None
            else sorted(set(route.targets))
        )
    else:
        effective_targets = sorted(set(camp.targets)) if camp is not None else None
    payload = {
        "route_id": route_id,
        "campaign_id": camp_id,
        "effective_targets": effective_targets,
        "mode": route.mode,
        "action": route.action,
        "filters": route.filters.model_dump(mode="json"),
        "custom_filters": list(route.custom_filters),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def compute_legacy_route_binding_fingerprint(
    route_id: str,
    route: RouteEntryConfig,
    camp_id: str | None,
    camp: CampaignConfig | None,
) -> str:
    """Legacy pre-Wave-5 fingerprint formula accepted for unchanged routes on upgrade."""
    payload = {
        "route_id": route_id,
        "campaign_id": camp_id,
        "camp_targets": sorted(camp.targets) if camp is not None else None,
        "targets": sorted(route.targets),
        "mode": route.mode,
        "action": route.action,
        "filters": route.filters.model_dump(mode="json"),
        "custom_filters": list(route.custom_filters),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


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
        *,
        initial_paused: Collection[str] | None = None,
    ) -> None:
        self._routes = routes
        self._bus = bus
        self._timers = timers
        self._pipeline = pipeline
        self._registry = registry
        self._targets = targets
        self._state = state
        self._paused: set[str] = {rid for rid in (initial_paused or ()) if rid in routes}
        self._route_timers: dict[str, str] = {}
        self._debounce_timers: dict[str, str] = {}
        self._continuation_timers: dict[str, str] = {}
        self._continuation_queues: dict[
            str, deque[tuple[TriggerMode, str | None, frozenset[str] | None, int | None]]
        ] = {}
        self._deferred_debounce: set[str] = set()
        self._flush_locks: dict[str, asyncio.Lock] = {}
        self._debounce_recovery_attempts: dict[str, int] = {}
        self._sub_ids: list[str] = []

    def _has_pending_continuation(self, route_id: str) -> bool:
        return route_id in self._continuation_timers or bool(
            self._continuation_queues.get(route_id)
        )

    @property
    def paused_routes(self) -> set[str]:
        """Return a copy of currently paused route IDs."""
        return set(self._paused)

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

        # Recover pending debounced buffers surviving a restart or hot-reload
        try:
            buffered_routes = set(await self._state.list_buffered_route_ids())
        except Exception:
            buffered_routes = set()
        for route_id, route in self._routes.items():
            if (
                route.enabled
                and route.mode == "event_driven"
                and route.debounce_seconds > 0
                and route_id not in self._paused
                and route_id in buffered_routes
            ):
                self._schedule_debounce(route_id, route)

    def _schedule_debounce(
        self,
        route_id: str,
        route: RouteEntryConfig,
        *,
        delay_seconds: float | None = None,
    ) -> None:
        prev_timer = self._debounce_timers.get(route_id)
        if prev_timer:
            self._timers.cancel(prev_timer)

        async def _flush() -> None:
            self._debounce_timers.pop(route_id, None)
            if route_id in self._paused:
                logger.debug("Skipping debounced flush for paused route '%s'", route_id)
                return
            if self._has_pending_continuation(route_id):
                self._deferred_debounce.add(route_id)
                logger.debug(
                    "Deferring debounced flush while continuation queued for '%s'", route_id
                )
                return
            await self._flush_buffer(route_id, route, TriggerMode.EVENT_DRIVEN)

        delay = route.debounce_seconds if delay_seconds is None else float(delay_seconds)
        self._debounce_timers[route_id] = self._timers.spawn_oneshot(
            _SCHEDULER_OWNER,
            f"debounce:{route_id}",
            _flush,
            delay_seconds=delay,
            metadata={"route_id": route_id, "kind": "debounce"},
        )

    def _schedule_continuation(
        self,
        route_id: str,
        route: RouteEntryConfig,
        trigger_mode: TriggerMode,
        *,
        triggered_by: str | None = None,
        allowed_targets_override: frozenset[str] | None = None,
        max_row_id: int | None = None,
        delay_seconds: float = 0.05,
    ) -> None:
        if trigger_mode == TriggerMode.MANUAL:
            # Cancel any competing debounce timer so EVENT_DRIVEN cannot steal/skip manual rows,
            # and remember to re-arm once all queued continuations drain.
            deb_timer = self._debounce_timers.pop(route_id, None)
            if deb_timer:
                self._timers.cancel(deb_timer)
                self._deferred_debounce.add(route_id)
        queue = self._continuation_queues.setdefault(route_id, deque())
        spec = (trigger_mode, triggered_by, allowed_targets_override, max_row_id)
        if spec not in queue:
            queue.append(spec)
        if route_id not in self._continuation_timers:
            self._arm_next_continuation(route_id, route, delay_seconds=delay_seconds)

    def _arm_next_continuation(
        self,
        route_id: str,
        route: RouteEntryConfig,
        *,
        delay_seconds: float = 0.05,
    ) -> None:
        async def _continue() -> None:
            self._continuation_timers.pop(route_id, None)
            queue = self._continuation_queues.get(route_id)
            if not queue:
                self._continuation_queues.pop(route_id, None)
                return
            trig_mode, trig_by, target_override, snap_max = queue.popleft()
            if not queue:
                self._continuation_queues.pop(route_id, None)
            try:
                if trig_mode != TriggerMode.MANUAL and route_id in self._paused:
                    logger.debug("Skipping continuation flush for paused route '%s'", route_id)
                    return
                await self._flush_buffer(
                    route_id,
                    route,
                    trig_mode,
                    dry_run=False,
                    triggered_by=trig_by,
                    allowed_targets_override=target_override,
                    max_row_id=snap_max,
                )
            finally:
                remaining_q = self._continuation_queues.get(route_id)
                if remaining_q and route_id not in self._continuation_timers:
                    self._arm_next_continuation(route_id, route, delay_seconds=0.05)
                elif not remaining_q:
                    self._continuation_queues.pop(route_id, None)

        self._continuation_timers[route_id] = self._timers.spawn_oneshot(
            _SCHEDULER_OWNER,
            f"continuation:{route_id}",
            _continue,
            delay_seconds=float(delay_seconds),
            metadata={"route_id": route_id, "kind": "continuation"},
        )

    def _schedule_debounce_recovery(self, route_id: str, route: RouteEntryConfig) -> None:
        attempt = self._debounce_recovery_attempts.get(route_id, 0) + 1
        self._debounce_recovery_attempts[route_id] = attempt
        base = max(float(route.debounce_seconds), 0.05)
        delay = min(300.0, base * (2 ** min(attempt - 1, 5)))
        logger.debug(
            "Scheduling debounced buffer recovery #%d for route '%s' in %.2fs",
            attempt,
            route_id,
            delay,
        )
        self._schedule_debounce(route_id, route, delay_seconds=delay)

    async def stop(self) -> None:
        for sub_id in self._sub_ids:
            self._bus.unsubscribe(sub_id)
        self._sub_ids.clear()
        self._timers.cancel_owner(_SCHEDULER_OWNER)
        self._route_timers.clear()
        self._debounce_timers.clear()
        self._continuation_timers.clear()
        self._continuation_queues.clear()
        self._deferred_debounce.clear()
        self._debounce_recovery_attempts.clear()

    def _binding_fingerprint(self, route_id: str, route: RouteEntryConfig) -> str:
        camp_id, camp = self._pipeline._find_campaign(route_id, route)
        return compute_route_binding_fingerprint(route_id, route, camp_id, camp)

    def _wire_event_route(self, route_id: str, route: RouteEntryConfig) -> None:
        async def _on_event(event: InternalEvent) -> None:
            if route_id in self._paused:
                return
            if self._pipeline.is_campaign_blocked(
                route_id, route, trigger_mode=TriggerMode.EVENT_DRIVEN
            ):
                return
            if not self._pipeline.matches_event(route, event):
                return
            if route.debounce_seconds > 0:
                await self._state.buffer_event(
                    route_id,
                    event.model_dump_json(),
                    binding_fingerprint=self._binding_fingerprint(route_id, route),
                )
                self._schedule_debounce(route_id, route)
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

        patterns = list(dict.fromkeys(route.filters.event_types or ["*"]))
        recent_ids: deque[str] = deque(maxlen=512)
        recent_set: set[str] = set()

        async def _dedup_on_event(event: InternalEvent) -> None:
            if len(patterns) > 1:
                if event.event_id in recent_set:
                    return
                if len(recent_ids) == recent_ids.maxlen:
                    recent_set.discard(recent_ids[0])
                recent_ids.append(event.event_id)
                recent_set.add(event.event_id)
            await _on_event(event)

        for pattern in patterns:
            self._sub_ids.append(
                self._bus.subscribe(pattern, _dedup_on_event, owner_id=_SCHEDULER_OWNER)
            )

    def _wire_digest_buffer(self, route_id: str, route: RouteEntryConfig) -> None:
        async def _buffer(event: InternalEvent) -> None:
            if route_id in self._paused:
                return
            if self._pipeline.is_campaign_blocked(
                route_id, route, trigger_mode=TriggerMode.EVENT_DRIVEN
            ):
                return
            if not self._pipeline.matches_event(route, event):
                return
            await self._state.buffer_event(
                route_id,
                event.model_dump_json(),
                binding_fingerprint=self._binding_fingerprint(route_id, route),
            )

        patterns = list(dict.fromkeys(route.filters.event_types or ["*"]))
        recent_ids: deque[str] = deque(maxlen=512)
        recent_set: set[str] = set()

        async def _dedup_buffer(event: InternalEvent) -> None:
            if len(patterns) > 1:
                if event.event_id in recent_set:
                    return
                if len(recent_ids) == recent_ids.maxlen:
                    recent_set.discard(recent_ids[0])
                recent_ids.append(event.event_id)
                recent_set.add(event.event_id)
            await _buffer(event)

        for pattern in patterns:
            self._sub_ids.append(
                self._bus.subscribe(pattern, _dedup_buffer, owner_id=_SCHEDULER_OWNER)
            )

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
        allowed_targets_override: frozenset[str] | None = None,
    ) -> ExecutionResult:
        if route.action == "digest":
            return await self._flush_buffer(
                route_id,
                route,
                trigger_mode,
                dry_run=dry_run,
                triggered_by=triggered_by,
                allowed_targets_override=allowed_targets_override,
            )
        target_ids = list(route.poll_targets or route.targets)
        if allowed_targets_override is not None:
            target_ids = [t for t in target_ids if t in allowed_targets_override]
        events = await self._poll_targets(target_ids, force=force)
        return await self._pipeline.execute(
            route_id,
            route,
            events,
            trigger_mode=trigger_mode,
            dry_run=dry_run,
            apply_filters=False,
            triggered_by=triggered_by,
            allowed_targets_override=allowed_targets_override,
        )

    async def _flush_buffer(
        self,
        route_id: str,
        route: RouteEntryConfig,
        trigger_mode: TriggerMode,
        *,
        dry_run: bool = False,
        triggered_by: str | None = None,
        allowed_targets_override: frozenset[str] | None = None,
        max_row_id: int | None = None,
    ) -> ExecutionResult:
        lock = self._flush_locks.setdefault(route_id, asyncio.Lock())
        async with lock:
            if trigger_mode == TriggerMode.EVENT_DRIVEN and self._has_pending_continuation(
                route_id
            ):
                self._deferred_debounce.add(route_id)
                logger.debug(
                    "Deferring event-driven flush for '%s' while continuation is queued", route_id
                )
                return ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=0,
                    events_filtered=0,
                    triggered_by=triggered_by,
                )
            if self._pipeline.is_campaign_blocked(route_id, route, trigger_mode=trigger_mode):
                return ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=0,
                    events_filtered=0,
                    triggered_by=triggered_by,
                )
            # Snapshot upper bound on manual flushes so continuations NEVER adopt future arrivals.
            if trigger_mode == TriggerMode.MANUAL and max_row_id is None:
                snap_max = await self._state.max_buffered_event_id(route_id)
                if snap_max is None:
                    return ExecutionResult(
                        route_id=route_id,
                        trigger_mode=trigger_mode,
                        status="skipped",
                        events_in=0,
                        events_filtered=0,
                        triggered_by=triggered_by,
                    )
                max_row_id = snap_max
            events: list[InternalEvent] = []
            valid_ids: list[int] = []
            filter_error_count = 0
            camp_id, camp = self._pipeline._find_campaign(route_id, route)
            current_fp = compute_route_binding_fingerprint(route_id, route, camp_id, camp)
            valid_fps = {current_fp}
            if not route.poll_targets:
                valid_fps.add(
                    compute_v6_route_binding_fingerprint(route_id, route, camp_id, camp)
                )
                valid_fps.add(
                    compute_legacy_route_binding_fingerprint(route_id, route, camp_id, camp)
                )
            allowed_exec_targets, allow_targetless = self._pipeline._compute_exec_target_scope(
                route, camp
            )
            page_size = MAX_TEMPLATE_BATCH_MESSAGES
            cursor_id = 0
            row_idx = 0
            has_overflow = False
            while True:
                page = await self._state.peek_buffered_events_with_meta(
                    route_id, limit=page_size, after_id=cursor_id, max_id=max_row_id
                )
                if not page:
                    break
                page_drop_ids: list[int] = []
                stopped_early = False
                for pos_in_page, (row_id, item, row_fp) in enumerate(page):
                    cursor_id = row_id
                    if not row_fp or row_fp not in valid_fps:
                        page_drop_ids.append(row_id)
                        row_idx += 1
                        continue
                    try:
                        ev = InternalEvent.model_validate_json(item)
                    except Exception as exc:
                        page_drop_ids.append(row_id)
                        logger.warning(
                            "Skipping malformed buffered event #%d (row=%d) for route '%s': %s",
                            row_idx,
                            row_id,
                            route_id,
                            _summarize_validation_error(exc),
                        )
                        row_idx += 1
                        continue
                    # Enforce current route/campaign target bindings and filter rules so events
                    # buffered under an older target, filter, or ownership config never leak across.
                    if allowed_exec_targets is not None and not (
                        ev.target_id in allowed_exec_targets if ev.target_id else allow_targetless
                    ):
                        page_drop_ids.append(row_id)
                        row_idx += 1
                        continue
                    try:
                        matched = self._pipeline.matches_event(route, ev, raise_on_error=True)
                    except Exception as exc:
                        filter_error_count += 1
                        logger.warning(
                            "Retaining buffered event #%d (row=%d) for route '%s' after filter "
                            "error: %s",
                            row_idx,
                            row_id,
                            route_id,
                            _sanitize_error_text(str(exc)),
                        )
                        row_idx += 1
                        continue
                    if not matched:
                        page_drop_ids.append(row_id)
                        row_idx += 1
                        continue
                    if not self._pipeline._allowed_by_client_options(route, ev, trigger_mode):
                        row_idx += 1
                        continue
                    if allowed_targets_override is not None and not (
                        ev.target_id in allowed_targets_override
                        if ev.target_id
                        else allow_targetless
                    ):
                        row_idx += 1
                        continue
                    events.append(ev)
                    valid_ids.append(row_id)
                    row_idx += 1
                    if len(events) >= page_size:
                        if pos_in_page + 1 < len(page):
                            has_overflow = True
                        else:
                            nxt = await self._state.peek_buffered_events_with_meta(
                                route_id, limit=1, after_id=cursor_id, max_id=max_row_id
                            )
                            has_overflow = bool(nxt)
                        stopped_early = True
                        break
                if not dry_run and page_drop_ids:
                    await self._state.delete_buffered_event_ids(route_id, page_drop_ids)
                if stopped_early or len(page) < page_size:
                    break

            if not events and filter_error_count > 0:
                if (
                    not dry_run
                    and route.enabled
                    and route.mode == "event_driven"
                    and route.debounce_seconds > 0
                    and route_id not in self._debounce_timers
                ):
                    self._schedule_debounce_recovery(route_id, route)
                return ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=filter_error_count,
                    events_filtered=0,
                    error=(
                        f"{filter_error_count} buffered event(s) failed filter evaluation "
                        "and were retained"
                    ),
                    triggered_by=triggered_by,
                )

            batch_events = events
            batch_ids = valid_ids
            chunk_size = len(batch_events)
            # Buffered inputs are consumed in the SAME transaction that records the outbound
            # intents; dynamically bisect when strict template budgets reject a large batch.
            while True:
                cur_events = batch_events[:chunk_size]
                cur_ids = batch_ids[:chunk_size]
                result = await self._pipeline.execute(
                    route_id,
                    route,
                    cur_events,
                    trigger_mode=trigger_mode,
                    dry_run=dry_run,
                    apply_filters=False,
                    triggered_by=triggered_by,
                    consume_buffer=(route_id, list(cur_ids)) if not dry_run and cur_ids else None,
                    allowed_targets_override=allowed_targets_override,
                )
                if result.budget_exceeded and chunk_size > 1:
                    chunk_size = max(1, chunk_size // 2)
                    has_overflow = True
                    logger.info(
                        "Bisecting buffered batch for route '%s' to %d event(s) after budget limit",
                        route_id,
                        chunk_size,
                    )
                    continue
                if result.budget_exceeded and chunk_size == 1 and not dry_run and cur_ids:
                    dl_ok = await self._pipeline.record_budget_dead_letter(
                        route_id,
                        route,
                        cur_events[0],
                        result.error or "Template budget exceeded",
                        consume_buffer=(route_id, list(cur_ids)),
                    )
                    if dl_ok:
                        result = result.model_copy(update={"outbox_recorded": True})
                        if len(batch_events) > 1:
                            has_overflow = True
                batch_ids = cur_ids
                break

            if not dry_run:
                if batch_ids and (result.outbox_recorded or result.status == "skipped"):
                    if not result.outbox_recorded and not result.buffer_already_consumed:
                        # Legitimately produced no output: nothing to record, drop this chunk only.
                        await self._state.delete_buffered_event_ids(route_id, batch_ids)
                    self._debounce_recovery_attempts.pop(route_id, None)
                remaining_count: int | None
                try:
                    remaining_count = await self._state.count_buffered_events(route_id)
                except Exception:
                    remaining_count = None
                if remaining_count == 0:
                    self._deferred_debounce.discard(route_id)
                    prev_timer = self._debounce_timers.pop(route_id, None)
                    if prev_timer:
                        self._timers.cancel(prev_timer)
                scheduled_more = False
                if batch_ids and (result.outbox_recorded or result.status == "skipped"):
                    if has_overflow and (route.enabled or trigger_mode == TriggerMode.MANUAL):
                        self._schedule_continuation(
                            route_id,
                            route,
                            trigger_mode,
                            triggered_by=triggered_by,
                            allowed_targets_override=allowed_targets_override,
                            max_row_id=max_row_id,
                            delay_seconds=0.05,
                        )
                        scheduled_more = True
                elif batch_ids:
                    logger.warning(
                        "Retaining %d buffered event(s) for route '%s' after %s failure: %s",
                        len(batch_ids),
                        route_id,
                        result.status,
                        result.error or "outbound intents not recorded",
                    )
                    if (
                        route.enabled
                        and route.mode == "event_driven"
                        and route.debounce_seconds > 0
                        and route_id not in self._paused
                    ):
                        self._schedule_debounce_recovery(route_id, route)
                        scheduled_more = True
                if not scheduled_more and not self._has_pending_continuation(route_id):
                    was_deferred = route_id in self._deferred_debounce
                    should_rearm = (
                        was_deferred
                        or trigger_mode == TriggerMode.MANUAL
                        or allowed_targets_override is not None
                        or max_row_id is not None
                        or (
                            bool(batch_ids)
                            and (result.outbox_recorded or result.status == "skipped")
                        )
                    )
                    if (
                        should_rearm
                        and (remaining_count is None or remaining_count > 0)
                        and route.enabled
                        and route_id not in self._paused
                        and route_id not in self._debounce_timers
                        and route.mode == "event_driven"
                        and route.debounce_seconds > 0
                    ):
                        self._deferred_debounce.discard(route_id)
                        self._schedule_debounce(route_id, route)
            return result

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

    def will_trigger_poll(
        self, route: RouteEntryConfig, *, buffered_count: int
    ) -> list[str]:
        """Return the exact list of target IDs ``trigger_route`` will poll for this route."""
        if route.mode in ("timed", "manual"):
            if route.action == "digest":
                return []
            return list(route.poll_targets or route.targets)
        if buffered_count > 0:
            return []
        return list(route.poll_targets or route.targets)

    async def trigger_route(
        self,
        route_id: str,
        *,
        force: bool = True,
        dry_run: bool = False,
        triggered_by: str | None = None,
        allow_poll: bool = True,
        allowed_targets_override: frozenset[str] | None = None,
    ) -> ExecutionResult:
        route = self._routes.get(route_id)
        if route is None:
            raise KeyError(f"Unknown route '{route_id}'")

        # If there is a pending debounce buffer, flush it; otherwise poll targets
        if route.mode == "timed" or route.mode == "manual":
            if route.action != "digest" and not allow_poll:
                return ExecutionResult(
                    route_id=route_id,
                    trigger_mode=TriggerMode.MANUAL,
                    status="skipped",
                    events_in=0,
                    events_filtered=0,
                    triggered_by=triggered_by,
                )
            return await self._execute_timed(
                route_id,
                route,
                force=force,
                trigger_mode=TriggerMode.MANUAL,
                dry_run=dry_run,
                triggered_by=triggered_by,
                allowed_targets_override=allowed_targets_override,
            )

        buffered = await self._state.count_buffered_events(route_id)
        if buffered > 0:
            return await self._flush_buffer(
                route_id,
                route,
                TriggerMode.MANUAL,
                dry_run=dry_run,
                triggered_by=triggered_by,
                allowed_targets_override=allowed_targets_override,
            )

        if not allow_poll:
            return ExecutionResult(
                route_id=route_id,
                trigger_mode=TriggerMode.MANUAL,
                status="skipped",
                events_in=0,
                events_filtered=0,
                triggered_by=triggered_by,
            )

        target_ids = list(route.poll_targets or route.targets)
        if allowed_targets_override is not None:
            target_ids = [t for t in target_ids if t in allowed_targets_override]
        events = await self._poll_targets(target_ids, force=force)
        return await self._pipeline.execute(
            route_id,
            route,
            events,
            trigger_mode=TriggerMode.MANUAL,
            dry_run=dry_run,
            apply_filters=False,
            triggered_by=triggered_by,
            allowed_targets_override=allowed_targets_override,
        )

    def pause_route(self, route_id: str) -> bool:
        if route_id not in self._routes:
            return False
        self._paused.add(route_id)
        prev_timer = self._debounce_timers.pop(route_id, None)
        if prev_timer:
            self._timers.cancel(prev_timer)
        return True

    def resume_route(self, route_id: str) -> bool:
        if route_id not in self._routes:
            return False
        self._paused.discard(route_id)
        route = self._routes[route_id]
        if (
            route.enabled
            and route.mode == "event_driven"
            and route.debounce_seconds > 0
            and route_id not in self._debounce_timers
        ):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:

                async def _reschedule_if_buffered() -> None:
                    try:
                        if (
                            route_id not in self._paused
                            and route_id not in self._debounce_timers
                            and await self._state.count_buffered_events(route_id) > 0
                        ):
                            self._schedule_debounce(route_id, route)
                    except Exception:
                        logger.debug(
                            "Failed checking buffered events on resume for route '%s'",
                            route_id,
                            exc_info=True,
                        )

                loop.create_task(_reschedule_if_buffered())
        return True

    def list_routes(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for route_id, route in self._routes.items():
            entry = route.model_dump(mode="json")
            entry["route_id"] = route_id
            entry["paused"] = route_id in self._paused
            entry["timer_id"] = self._route_timers.get(route_id)
            result.append(entry)
        return result
