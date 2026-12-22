"""Route pipeline executor: Filter -> Enrich -> Format -> Post."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import fnmatch
import logging
import re
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from edbridge.core.config import (
    CampaignConfig,
    DestinationEntryConfig,
    DestinationGroupConfig,
    RouteEntryConfig,
)
from edbridge.core.events import (
    DeliveryDisposition,
    DeliveryReceipt,
    ExecutionResult,
    InternalEvent,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore, _run_cleanup_shielded
from edbridge.core.targets import TargetRegistry

logger = logging.getLogger(__name__)


_UPDATE_KEY_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_]+)\}")
_URL_CREDS_RE = re.compile(r"(https?://)[^/@\s]+@")
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]+")
_WEBHOOK_TOKEN_RE = re.compile(r"(/webhooks/[^/\s]+/)[^\s/?#]+")


def _sanitize_error_text(error: str) -> str:
    """Redact credentials, query strings, and webhook tokens from stored error strings."""
    cleaned = _URL_CREDS_RE.sub(r"\1<redacted>@", error)
    cleaned = _WEBHOOK_TOKEN_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1?<redacted>", cleaned)
    return cleaned


def _render_update_key(template: str | None, *, route_id: str, event: InternalEvent) -> str | None:
    if not template:
        return None
    mapping: dict[str, Any] = {
        "route_id": route_id,
        "target_id": event.target_id or "none",
        "event_type": event.event_type,
        "source_id": event.source_id,
    }
    for key, value in event.data.items():
        if isinstance(value, (str, int, float)):
            mapping.setdefault(key, value)

    def _replace(match: re.Match[str]) -> str:
        k = match.group(1)
        return str(mapping[k]) if k in mapping else match.group(0)

    return _UPDATE_KEY_TOKEN_RE.sub(_replace, template)


def compute_retry_delay(attempt_count: int, backoff_schedule: list[int] | None) -> int:
    """Return exponential backoff seconds for the given failed attempt number (1-indexed)."""
    schedule = [int(s) for s in (backoff_schedule or [30, 120, 600]) if int(s) > 0]
    if not schedule:
        return 30
    idx = min(max(0, int(attempt_count) - 1), len(schedule) - 1)
    return schedule[idx]


class DeliveryCoordinator:
    """Process-level delivery coordinator shared across hot-reloads.

    Maintains refcounted per-key update and idempotency locks (evicting inactive
    entries to prevent unbounded memory growth), active in-flight idempotency
    waiters, and an in-memory accepted-revision floor so stale retries cannot
    overwrite newer accepted updates even if post-acceptance DB bookkeeping fails.
    """

    def __init__(self) -> None:
        self._update_locks: dict[tuple[str, str], tuple[asyncio.Lock, int]] = {}
        self._idem_locks: dict[tuple[str, str], tuple[asyncio.Lock, int]] = {}
        self._idem_waiters: dict[tuple[str, str], asyncio.Future[DeliveryReceipt]] = {}
        self._accepted_revision_floor: dict[tuple[str, str], int] = {}

    @contextlib.asynccontextmanager
    async def lock_update(self, dest_id: str, update_key: str) -> AsyncIterator[None]:
        key = (dest_id, update_key)
        lock, refs = self._update_locks.get(key, (asyncio.Lock(), 0))
        self._update_locks[key] = (lock, refs + 1)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_refs = self._update_locks.get(key, (lock, 1))
            remaining = cur_refs - 1
            if remaining <= 0 and not cur_lock.locked():
                self._update_locks.pop(key, None)
            else:
                self._update_locks[key] = (cur_lock, max(0, remaining))

    @contextlib.asynccontextmanager
    async def lock_idempotency(self, dest_id: str, idem_key: str) -> AsyncIterator[None]:
        key = (dest_id, idem_key)
        lock, refs = self._idem_locks.get(key, (asyncio.Lock(), 0))
        self._idem_locks[key] = (lock, refs + 1)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_refs = self._idem_locks.get(key, (lock, 1))
            remaining = cur_refs - 1
            if remaining <= 0 and not cur_lock.locked():
                self._idem_locks.pop(key, None)
            else:
                self._idem_locks[key] = (cur_lock, max(0, remaining))

    def get_waiter(
        self, key: tuple[str, str]
    ) -> asyncio.Future[DeliveryReceipt] | None:
        return self._idem_waiters.get(key)

    def set_waiter(
        self, key: tuple[str, str], future: asyncio.Future[DeliveryReceipt]
    ) -> None:
        self._idem_waiters[key] = future

    def resolve_waiter(
        self,
        key: tuple[str, str],
        future: asyncio.Future[DeliveryReceipt],
        receipt: DeliveryReceipt,
    ) -> None:
        if self._idem_waiters.get(key) is future:
            self._idem_waiters.pop(key, None)
        if not future.done():
            future.set_result(receipt)

    def get_accepted_revision_floor(self, dest_id: str, update_key: str) -> int:
        return self._accepted_revision_floor.get((dest_id, update_key), 0)

    def record_accepted_revision_floor(
        self, dest_id: str, update_key: str, revision: int
    ) -> None:
        if revision <= 0:
            return
        key = (dest_id, update_key)
        prev = self._accepted_revision_floor.get(key, 0)
        if revision > prev:
            self._accepted_revision_floor[key] = revision


class Pipeline:
    """Executes Filter -> Enrich -> Format -> Post with fault isolation."""

    def __init__(
        self,
        registry: PluginRegistry,
        targets: TargetRegistry,
        destinations: dict[str, DestinationEntryConfig],
        state: StateStore,
        *,
        destination_groups: dict[str, DestinationGroupConfig] | None = None,
        campaigns: dict[str, CampaignConfig] | None = None,
        retry_enabled: bool = True,
        retry_max_attempts: int = 4,
        retry_backoff_seconds: list[int] | None = None,
        coordinator: DeliveryCoordinator | None = None,
    ) -> None:
        self._registry = registry
        self._targets = targets
        self._destinations = destinations
        self._destination_groups = destination_groups or {}
        self._campaigns = campaigns or {}
        self._state = state
        self._retry_enabled = bool(retry_enabled)
        self._retry_max_attempts = max(1, int(retry_max_attempts))
        self._retry_backoff_seconds = list(retry_backoff_seconds or [30, 120, 600])
        # Shared in-process delivery coordinator surviving hot-reloads when passed by BridgeApp.
        self._coordinator = coordinator or DeliveryCoordinator()
        self._update_locks = self._coordinator._update_locks
        self._idem_locks = self._coordinator._idem_locks
        self._idem_waiters = self._coordinator._idem_waiters

    def _find_campaign(
        self, route_id: str, route: RouteEntryConfig
    ) -> tuple[str | None, CampaignConfig | None]:
        if route.campaign_id and route.campaign_id in self._campaigns:
            return route.campaign_id, self._campaigns[route.campaign_id]
        for cid, camp in self._campaigns.items():
            if route_id in camp.routes:
                return cid, camp
        return None, None

    def _resolve_destinations_with_errors(
        self, route: RouteEntryConfig
    ) -> tuple[list[str], list[str]]:
        seen: set[str] = set()
        out: list[str] = []
        missing_groups: list[str] = []
        for did in route.destinations:
            if did and did not in seen:
                seen.add(did)
                out.append(did)
        for gid in route.destination_groups:
            grp = self._destination_groups.get(gid)
            if grp is None:
                missing_groups.append(gid)
                continue
            for did in grp.destinations:
                if did and did not in seen:
                    seen.add(did)
                    out.append(did)
        return out, missing_groups

    def _resolve_destinations(self, route: RouteEntryConfig) -> list[str]:
        dests, _ = self._resolve_destinations_with_errors(route)
        return dests

    def matches_event(self, route: RouteEntryConfig, event: InternalEvent) -> bool:
        """Check whether an event matches a route's filters and target binding."""
        if route.targets and (not event.target_id or event.target_id not in route.targets):
            return False

        if route.filters.event_types and not any(
            fnmatch.fnmatchcase(event.event_type, pat) for pat in route.filters.event_types
        ):
            return False

        if route.filters.has_traits:
            present = {k for k, v in event.traits.items() if v is not None}
            if not set(route.filters.has_traits).issubset(present):
                return False

        if route.filters.extends_type and not self._registry.types.is_subtype(
            event.event_type, route.filters.extends_type
        ):
            return False

        if route.filters.target_tags:
            if not event.target_id:
                return False
            target = self._targets.get(event.target_id)
            if target is None or not set(route.filters.target_tags).intersection(target.tags):
                return False

        for filter_name in route.custom_filters:
            custom = self._registry.filters.get(filter_name)
            if custom is None:
                logger.warning("Unknown custom filter '%s' on route", filter_name)
                continue
            if not custom.matches(event, config=route.filters.extra):
                return False

        return True

    def _allowed_by_client_options(
        self, route: RouteEntryConfig, event: InternalEvent, trigger_mode: TriggerMode
    ) -> bool:
        if trigger_mode == TriggerMode.MANUAL:
            return True
        if route.is_recorder:
            # Explicit opt-in required from client metadata when present
            if "auto_record" in event.metadata:
                return bool(event.metadata["auto_record"])
            return True
        return event.metadata.get("auto_post") is not False

    async def execute(
        self,
        route_id: str,
        route: RouteEntryConfig,
        events: list[InternalEvent],
        *,
        trigger_mode: TriggerMode,
        dry_run: bool = False,
        apply_filters: bool = True,
        triggered_by: str | None = None,
        batch_idempotency_prefix: str | None = None,
    ) -> ExecutionResult:
        started = time.perf_counter()
        events_in = len(events)

        camp_id, camp = self._find_campaign(route_id, route)
        if camp is not None and not camp.enabled and trigger_mode != TriggerMode.MANUAL:
            return await self._finish(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=0,
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            )

        if apply_filters:
            filtered = [
                e
                for e in events
                if self.matches_event(route, e)
                and self._allowed_by_client_options(route, e, trigger_mode)
            ]
        else:
            filtered = [
                e for e in events if self._allowed_by_client_options(route, e, trigger_mode)
            ]

        if not filtered:
            return await self._finish(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=0,
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            )

        # Attach combined multi-source lookup & campaign context for templates
        sources_map: dict[str, Any] = {}
        for ev in filtered:
            if ev.target_id:
                sources_map[ev.target_id] = ev.model_dump(mode="json")
        camp_ctx = (
            {
                "campaign_id": camp_id,
                "name": camp.name or camp_id,
                "domain": camp.domain,
                "color": camp.color,
                "tags": list(camp.tags),
                **dict(camp.variables),
            }
            if camp is not None
            else None
        )

        # Enrich sequentially (fault-isolated; deep-copy each event to avoid cross-route mutation)
        enriched: list[InternalEvent] = []
        for event in filtered:
            current = event.model_copy(deep=True)
            if sources_map and "sources" not in current.context:
                current.context["sources"] = copy.deepcopy(sources_map)
            if camp_ctx is not None:
                current.context["campaign"] = copy.deepcopy(camp_ctx)
            for provider_name in route.enrichers:
                provider = self._registry.providers.get(provider_name)
                if provider is None:
                    logger.warning(
                        "Route '%s' references unknown enricher '%s'", route_id, provider_name
                    )
                    continue
                try:
                    current = await provider.enrich(current)
                except Exception:
                    logger.exception(
                        "Enricher '%s' failed for route '%s' event '%s'",
                        provider_name,
                        route_id,
                        current.event_id,
                    )
            enriched.append(current)

        # Format
        formatter = self._registry.formatters.get(route.formatter)
        if formatter is None:
            return await self._finish(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=f"Unknown formatter '{route.formatter}'",
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            )

        try:
            if len(enriched) == 1:
                messages = formatter.format_event(enriched[0])
            else:
                messages = formatter.format_batch(enriched)
        except Exception as exc:
            logger.exception("Formatter '%s' failed for route '%s'", route.formatter, route_id)
            return await self._finish(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=str(exc),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            )

        # Apply route-level post_mode, update_key, and deterministic batch idempotency defaults
        anchor = enriched[-1]
        for idx, msg in enumerate(messages):
            if msg.post_mode == "create" and route.post_mode == "update_or_create":
                msg.post_mode = "update_or_create"
            if not msg.update_key and route.update_key:
                msg.update_key = _render_update_key(
                    route.update_key, route_id=route_id, event=anchor
                )
            if batch_idempotency_prefix and not msg.idempotency_key:
                msg.idempotency_key = f"{batch_idempotency_prefix}:{idx}"

        if not messages:
            return await self._finish(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                )
            )

        if dry_run:
            return ExecutionResult(
                route_id=route_id,
                trigger_mode=trigger_mode,
                status="dry_run",
                events_in=events_in,
                events_filtered=len(filtered),
                messages_out=len(messages),
                preview=messages,
                triggered_by=triggered_by,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        # Post fan-out (isolated per destination & message, expanding bundles)
        dest_ids, missing_groups = self._resolve_destinations_with_errors(route)
        receipts = await self._deliver_all(
            route_id, dest_ids, messages, enriched, missing_groups=missing_groups
        )
        success_count = sum(1 for r in receipts if r.success)
        if not receipts:
            status = "skipped"
        elif success_count == len(receipts):
            status = "ok"
        elif success_count > 0:
            status = "partial"
        else:
            status = "error"

        return await self._finish(
            ExecutionResult(
                route_id=route_id,
                trigger_mode=trigger_mode,
                status=status,
                events_in=events_in,
                events_filtered=len(filtered),
                messages_out=len(messages),
                receipts=receipts,
                error=None
                if status in ("ok", "partial")
                else "; ".join(r.error or "delivery failed" for r in receipts if not r.success),
                triggered_by=triggered_by,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        )

    async def _deliver_all(
        self,
        route_id: str,
        destination_ids: list[str],
        messages: list[OutboundMessage],
        events: list[InternalEvent],
        *,
        missing_groups: list[str] | None = None,
    ) -> list[DeliveryReceipt]:
        coros = []
        pre_receipts: list[DeliveryReceipt] = []
        for gid in missing_groups or []:
            err = f"Unknown destination group '{gid}'"
            logger.warning("Route '%s': %s", route_id, err)
            dest_label = f"group:{gid}"
            for msg in messages:
                disposition: DeliveryDisposition = "unresolved"
                delivery_id: str | None = None
                if self._retry_enabled:
                    ok_enq, delivery_id, enq_status = await self._enqueue_failure(
                        route_id=route_id,
                        dest_id=dest_label,
                        msg=msg,
                        events=events,
                        error=err,
                        force_dead_letter=True,
                    )
                    if ok_enq:
                        disposition = (
                            "dead_lettered" if enq_status == "dead_letter" else "retry_queued"
                        )
                pre_receipts.append(
                    DeliveryReceipt(
                        destination_id=dest_label,
                        success=False,
                        error=err,
                        disposition=disposition,
                        delivery_id=delivery_id,
                    )
                )
        for dest_id in destination_ids:
            dest_cfg = self._destinations.get(dest_id)
            if dest_cfg is None:
                err = f"Unknown destination '{dest_id}'"
                logger.warning("Route '%s' references unknown destination '%s'", route_id, dest_id)
                for msg in messages:
                    disposition = "unresolved"
                    delivery_id = None
                    if self._retry_enabled:
                        ok_enq, delivery_id, enq_status = await self._enqueue_failure(
                            route_id=route_id,
                            dest_id=dest_id,
                            msg=msg,
                            events=events,
                            error=err,
                            force_dead_letter=True,
                        )
                        if ok_enq:
                            disposition = (
                                "dead_lettered" if enq_status == "dead_letter" else "retry_queued"
                            )
                    pre_receipts.append(
                        DeliveryReceipt(
                            destination_id=dest_id,
                            success=False,
                            error=err,
                            disposition=disposition,
                            delivery_id=delivery_id,
                        )
                    )
                continue
            if not dest_cfg.enabled:
                continue
            sink = self._registry.sinks.get(dest_cfg.plugin)
            if sink is None:
                err = f"Unknown or unavailable sink plugin '{dest_cfg.plugin}'"
                logger.warning("Destination '%s': %s", dest_id, err)
                for msg in messages:
                    disposition = "unresolved"
                    delivery_id = None
                    if self._retry_enabled:
                        ok_enq, delivery_id, enq_status = await self._enqueue_failure(
                            route_id=route_id,
                            dest_id=dest_id,
                            msg=msg,
                            events=events,
                            error=err,
                        )
                        if ok_enq:
                            disposition = (
                                "dead_lettered"
                                if enq_status == "dead_letter"
                                else ("accepted" if enq_status == "dismissed" else "retry_queued")
                            )
                    pre_receipts.append(
                        DeliveryReceipt(
                            destination_id=dest_id,
                            success=False,
                            error=err,
                            disposition=disposition,
                            delivery_id=delivery_id,
                        )
                    )
                continue
            for msg in messages:
                coros.append(
                    self._send_one(
                        sink,
                        dest_id,
                        dest_cfg.settings,
                        msg,
                        events,
                        route_id=route_id,
                        enqueue_on_failure=True,
                    )
                )

        if not coros:
            return pre_receipts
        return pre_receipts + list(await asyncio.gather(*coros))

    async def _enqueue_failure(
        self,
        *,
        route_id: str,
        dest_id: str,
        msg: OutboundMessage,
        events: list[InternalEvent],
        error: str,
        revision: int | None = None,
        retry_after_seconds: float | None = None,
        force_dead_letter: bool = False,
        status_override: str | None = None,
    ) -> tuple[bool, str | None, str | None]:
        """Persist a failed delivery to the outbox. Returns ``(persisted, delivery_id, status)``."""
        try:
            max_attempts = 1 if force_dead_letter else self._retry_max_attempts
            base_delay = float(compute_retry_delay(1, self._retry_backoff_seconds))
            if retry_after_seconds is not None and retry_after_seconds > base_delay:
                delay = float(retry_after_seconds)
            else:
                delay = base_delay
            next_retry_at = (
                (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                if max_attempts > 1 and status_override != "uncertain"
                else None
            )
            update_key = msg.update_key if msg.post_mode == "update_or_create" else None
            did, persisted_status = await self._state.enqueue_delivery_retry_with_status(
                route_id=route_id or "manual",
                destination_id=dest_id,
                message_dict=msg.model_dump(mode="json"),
                error=_sanitize_error_text(error or "Delivery failed"),
                max_attempts=max_attempts,
                next_retry_at=next_retry_at,
                events=[e.model_dump(mode="json") for e in events] if events else None,
                update_key=update_key,
                revision=revision,
                status_override=status_override,
            )
            return True, did, persisted_status
        except Exception:
            logger.exception(
                "Failed to persist failed delivery to retry outbox (destination=%s)", dest_id
            )
            return False, None, None

    async def deliver_single(
        self,
        destination_id: str,
        msg: OutboundMessage,
        *,
        events: list[InternalEvent] | None = None,
        revision: int | None = None,
    ) -> DeliveryReceipt:
        """Deliver one outbound message to a configured destination without re-enqueueing."""
        dest_cfg = self._destinations.get(destination_id)
        if dest_cfg is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Unknown destination '{destination_id}'",
                disposition="unresolved",
            )
        if not dest_cfg.enabled:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Destination '{destination_id}' is disabled",
                disposition="unresolved",
            )
        sink = self._registry.sinks.get(dest_cfg.plugin)
        if sink is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Unknown sink plugin '{dest_cfg.plugin}'",
                disposition="unresolved",
            )
        return await self._send_one(
            sink,
            destination_id,
            dest_cfg.settings,
            msg,
            events or [],
            enqueue_on_failure=False,
            revision=revision,
        )

    async def _send_one(
        self,
        sink: Any,
        dest_id: str,
        settings: dict[str, Any],
        msg: OutboundMessage,
        events: list[InternalEvent],
        *,
        route_id: str = "",
        enqueue_on_failure: bool = False,
        revision: int | None = None,
    ) -> DeliveryReceipt:
        idem_key = msg.idempotency_key
        idem_tuple = (dest_id, idem_key) if idem_key else None
        owner_token: str | None = None
        waiter_future: asyncio.Future[DeliveryReceipt] | None = None
        entered_sending = False

        if idem_tuple is not None and idem_key is not None:
            waiter_to_await: asyncio.Future[DeliveryReceipt] | None = None
            async with self._coordinator.lock_idempotency(dest_id, idem_key):
                active_waiter = self._coordinator.get_waiter(idem_tuple)
                if active_waiter is not None:
                    # Another coroutine in this process owns the active reservation; wait for its
                    # authoritative outcome rather than returning a speculative success.
                    waiter_to_await = active_waiter
                else:
                    candidate_token = str(uuid4())
                    try:
                        acquired, existing = await self._state.acquire_idempotency_lease(
                            dest_id, idem_key, candidate_token
                        )
                    except BaseException:
                        # Cancellation or error may occur around SQLite COMMIT; release our
                        # unique candidate_token unconditionally so no orphaned lease remains.
                        try:
                            await _run_cleanup_shielded(
                                self._state.release_idempotency_lease(
                                    dest_id, idem_key, candidate_token
                                )
                            )
                        except BaseException:
                            logger.warning(
                                "Failed releasing interrupted idempotency reservation "
                                "(destination=%s, idempotency_key=%s)",
                                dest_id,
                                idem_key,
                                exc_info=True,
                            )
                        raise
                    if acquired:
                        owner_token = candidate_token
                        waiter_future = asyncio.get_running_loop().create_future()
                        self._coordinator.set_waiter(idem_tuple, waiter_future)
                    else:
                        existing_state = str((existing or {}).get("state") or "")
                        if existing_state == "accepted":
                            logger.debug(
                                "Skipping duplicate accepted message "
                                "(destination=%s, idempotency_key=%s)",
                                dest_id,
                                idem_key,
                            )
                            return DeliveryReceipt(
                                destination_id=dest_id,
                                success=True,
                                external_message_id=(existing or {}).get("external_message_id"),
                                updated=False,
                                disposition="accepted",
                            )
                        err_msg = (existing or {}).get("error") or (
                            f"Idempotency key '{idem_key}' is in '{existing_state or 'unknown'}' "
                            "state; external outcome is uncertain"
                        )
                        return DeliveryReceipt(
                            destination_id=dest_id,
                            success=False,
                            error=err_msg,
                            disposition="uncertain",
                        )

            if waiter_to_await is not None:
                owner_receipt = await asyncio.shield(waiter_to_await)
                return owner_receipt.model_copy(update={"updated": False})

        def _resolve_waiter(final_receipt: DeliveryReceipt) -> None:
            if idem_tuple is not None and waiter_future is not None:
                self._coordinator.resolve_waiter(idem_tuple, waiter_future, final_receipt)

        try:
            # Allocate a monotonic revision BEFORE waiting on the per-key coordinator lock
            # so arrival order defines revision order even under concurrency.
            is_update_mode = bool(msg.post_mode == "update_or_create" and msg.update_key)
            effective_revision = revision
            if is_update_mode and effective_revision is None and msg.update_key:
                try:
                    effective_revision = await self._state.next_update_revision(
                        dest_id, msg.update_key
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to allocate update revision (destination=%s, update_key=%s); "
                        "failing closed to preserve update ordering",
                        dest_id,
                        msg.update_key,
                        exc_info=True,
                    )
                    if owner_token is not None and idem_key is not None:
                        try:
                            await self._state.release_idempotency_lease(
                                dest_id, idem_key, owner_token
                            )
                        except Exception:
                            logger.warning(
                                "Failed releasing idempotency lease after revision error",
                                exc_info=True,
                            )
                    fail_closed_receipt = DeliveryReceipt(
                        destination_id=dest_id,
                        success=False,
                        error=_sanitize_error_text(f"Failed to allocate update revision: {exc}"),
                        disposition="unresolved",
                    )
                    _resolve_waiter(fail_closed_receipt)
                    return fail_closed_receipt

            async def _execute_delivery() -> DeliveryReceipt:
                nonlocal entered_sending

                # Check if a newer revision has already been accepted before touching the sink.
                if is_update_mode and msg.update_key and effective_revision is not None:
                    floor_rev = self._coordinator.get_accepted_revision_floor(
                        dest_id, msg.update_key
                    )
                    try:
                        db_accepted_rev = await self._state.get_accepted_update_revision(
                            dest_id, msg.update_key
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed reading accepted update revision "
                            "(destination=%s, update_key=%s); failing closed",
                            dest_id,
                            msg.update_key,
                            exc_info=True,
                        )
                        if owner_token is not None and idem_key is not None:
                            try:
                                await self._state.release_idempotency_lease(
                                    dest_id, idem_key, owner_token
                                )
                            except Exception:
                                logger.warning(
                                    "Failed releasing idempotency lease after lookup error",
                                    exc_info=True,
                                )
                        return DeliveryReceipt(
                            destination_id=dest_id,
                            success=False,
                            error=_sanitize_error_text(
                                f"Failed checking accepted update revision: {exc}"
                            ),
                            disposition="unresolved",
                        )
                    accepted_rev = max(floor_rev, db_accepted_rev or 0)
                    if accepted_rev > 0 and accepted_rev >= effective_revision:
                        logger.debug(
                            "Skipping superseded update revision %d <= accepted %d "
                            "(destination=%s, update_key=%s)",
                            effective_revision,
                            accepted_rev,
                            dest_id,
                            msg.update_key,
                        )
                        if owner_token is not None and idem_key is not None:
                            try:
                                await self._state.mark_idempotency_accepted(
                                    dest_id, idem_key, owner_token, updated=False
                                )
                            except Exception:
                                logger.warning(
                                    "Failed finalizing superseded idempotency lease",
                                    exc_info=True,
                                )
                        return DeliveryReceipt(
                            destination_id=dest_id,
                            success=True,
                            updated=False,
                            superseded=True,
                            disposition="accepted",
                        )

                if owner_token is not None and idem_key is not None:
                    await self._state.mark_idempotency_sending(dest_id, idem_key, owner_token)
                    entered_sending = True

                try:
                    receipt = await sink.send(
                        msg, destination_id=dest_id, settings=settings, events=events
                    )
                    if receipt.error:
                        receipt = receipt.model_copy(
                            update={"error": _sanitize_error_text(receipt.error)}
                        )
                except Exception as exc:
                    logger.exception("Sink delivery failed: destination=%s", dest_id)
                    receipt = DeliveryReceipt(
                        destination_id=dest_id,
                        success=False,
                        error=_sanitize_error_text(str(exc)),
                        disposition="unresolved",
                    )

                if receipt.success:
                    receipt = receipt.model_copy(update={"disposition": "accepted"})
                    # Update in-memory floor immediately before DB persistence so stale retries
                    # cannot overwrite this accepted update even if DB bookkeeping fails.
                    if (
                        is_update_mode
                        and msg.update_key
                        and effective_revision is not None
                        and effective_revision > 0
                    ):
                        self._coordinator.record_accepted_revision_floor(
                            dest_id, msg.update_key, effective_revision
                        )
                    # Post-acceptance bookkeeping is strictly isolated so an already-accepted
                    # external send is never turned into a failed receipt or duplicate retry.
                    if owner_token is not None and idem_key is not None:
                        try:
                            await self._state.mark_idempotency_accepted(
                                dest_id,
                                idem_key,
                                owner_token,
                                external_message_id=receipt.external_message_id,
                                updated=receipt.updated,
                            )
                        except Exception:
                            logger.warning(
                                "Post-delivery idempotency bookkeeping failed "
                                "(destination=%s, idempotency_key=%s)",
                                dest_id,
                                idem_key,
                                exc_info=True,
                            )
                    if is_update_mode and msg.update_key:
                        try:
                            if effective_revision is not None:
                                await self._state.record_accepted_update_revision(
                                    dest_id, msg.update_key, effective_revision
                                )
                            else:
                                await self._state.supersede_pending_update_key(
                                    dest_id, msg.update_key
                                )
                        except Exception:
                            logger.warning(
                                "Post-delivery supersession bookkeeping failed "
                                "(destination=%s, update_key=%s)",
                                dest_id,
                                msg.update_key,
                                exc_info=True,
                            )
                    return receipt

                # Uncertain external outcome: preserve idempotency fence and never auto-retry.
                if receipt.disposition == "uncertain":
                    err_txt = receipt.error or "Delivery outcome is uncertain"
                    if owner_token is not None and idem_key is not None:
                        try:
                            await self._state.mark_idempotency_uncertain(
                                dest_id, idem_key, owner_token, error=err_txt
                            )
                        except Exception:
                            logger.warning(
                                "Failed marking idempotency lease uncertain "
                                "(destination=%s, idempotency_key=%s)",
                                dest_id,
                                idem_key,
                                exc_info=True,
                            )
                    delivery_id = receipt.delivery_id
                    if enqueue_on_failure and self._retry_enabled:
                        ok_enq, enq_did, _ = await self._enqueue_failure(
                            route_id=route_id,
                            dest_id=dest_id,
                            msg=msg,
                            events=events,
                            error=err_txt,
                            revision=effective_revision,
                            status_override="uncertain",
                        )
                        if ok_enq:
                            delivery_id = enq_did
                    return receipt.model_copy(
                        update={"disposition": "uncertain", "delivery_id": delivery_id}
                    )

                # Definite pre-acceptance failure: release idempotency lease so retries can run.
                if owner_token is not None and idem_key is not None:
                    try:
                        await self._state.release_idempotency_lease(
                            dest_id, idem_key, owner_token
                        )
                    except Exception:
                        logger.warning(
                            "Failed to release idempotency lease after failed delivery "
                            "(destination=%s, idempotency_key=%s)",
                            dest_id,
                            idem_key,
                            exc_info=True,
                        )

                disposition: DeliveryDisposition = receipt.disposition or "unresolved"
                delivery_id = receipt.delivery_id
                if enqueue_on_failure and self._retry_enabled:
                    ok_enq, enq_did, enq_status = await self._enqueue_failure(
                        route_id=route_id,
                        dest_id=dest_id,
                        msg=msg,
                        events=events,
                        error=receipt.error or "Delivery failed",
                        revision=effective_revision,
                        retry_after_seconds=receipt.retry_after_seconds,
                    )
                    if ok_enq:
                        delivery_id = enq_did
                        if enq_status == "dead_letter":
                            disposition = "dead_lettered"
                        elif enq_status == "dismissed":
                            disposition = "accepted"
                        elif enq_status == "uncertain":
                            disposition = "uncertain"
                        else:
                            disposition = "retry_queued"
                    else:
                        disposition = "unresolved"
                return receipt.model_copy(
                    update={"disposition": disposition, "delivery_id": delivery_id}
                )

            if is_update_mode and msg.update_key:
                async with self._coordinator.lock_update(dest_id, msg.update_key):
                    final_receipt = await _execute_delivery()
            else:
                final_receipt = await _execute_delivery()

            _resolve_waiter(final_receipt)
            return final_receipt
        except BaseException as exc:
            # Handle cancellation or unexpected BaseException cleanly:
            # - Before sink.send() started: release reservation so a later retry can proceed.
            # - After sink.send() started: mark uncertain so callers never see false success.
            # Always resolve any waiting duplicate callers even if cleanup itself faults.
            fallback_receipt: DeliveryReceipt
            if owner_token is not None and idem_key is not None:
                if entered_sending:
                    err_txt = (
                        "Delivery interrupted while in flight; external outcome uncertain"
                        if isinstance(exc, asyncio.CancelledError)
                        else f"Delivery interrupted: {exc}"
                    )
                    fallback_receipt = DeliveryReceipt(
                        destination_id=dest_id,
                        success=False,
                        error=_sanitize_error_text(err_txt),
                        disposition="uncertain",
                    )
                    try:
                        await _run_cleanup_shielded(
                            self._state.mark_idempotency_uncertain(
                                dest_id, idem_key, owner_token, error=err_txt
                            )
                        )
                    except BaseException:
                        logger.warning(
                            "Failed marking interrupted idempotency lease uncertain "
                            "(destination=%s, idempotency_key=%s)",
                            dest_id,
                            idem_key,
                            exc_info=True,
                        )
                else:
                    fallback_receipt = DeliveryReceipt(
                        destination_id=dest_id,
                        success=False,
                        error="Delivery cancelled before external send",
                        disposition="unresolved",
                    )
                    try:
                        await _run_cleanup_shielded(
                            self._state.release_idempotency_lease(dest_id, idem_key, owner_token)
                        )
                    except BaseException:
                        logger.warning(
                            "Failed releasing interrupted idempotency lease "
                            "(destination=%s, idempotency_key=%s)",
                            dest_id,
                            idem_key,
                            exc_info=True,
                        )
            else:
                fallback_receipt = DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error=_sanitize_error_text(str(exc) or type(exc).__name__),
                    disposition="uncertain" if entered_sending else "unresolved",
                )
            _resolve_waiter(fallback_receipt)
            raise
        finally:
            if waiter_future is not None and not waiter_future.done():
                _resolve_waiter(
                    DeliveryReceipt(
                        destination_id=dest_id,
                        success=False,
                        error="Delivery terminated unexpectedly",
                        disposition="uncertain" if entered_sending else "unresolved",
                    )
                )

    async def _finish(self, result: ExecutionResult) -> ExecutionResult:
        try:
            await self._state.record_run(
                run_id=result.run_id,
                route_id=result.route_id,
                trigger_mode=result.trigger_mode.value,
                status=result.status,
                events_in=result.events_in,
                messages_out=result.messages_out,
                duration_ms=result.duration_ms,
                error=result.error,
                triggered_by=result.triggered_by,
                created_at=result.timestamp.isoformat(),
            )
        except Exception:
            logger.exception("Failed to persist run history for route '%s'", result.route_id)
        return result
