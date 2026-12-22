"""Route pipeline executor: Filter -> Enrich -> Format -> Post."""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from edbridge.core.config import (
    CampaignConfig,
    DestinationEntryConfig,
    DestinationGroupConfig,
    RouteEntryConfig,
)
from edbridge.core.events import (
    DeliveryReceipt,
    ExecutionResult,
    InternalEvent,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore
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

        # Enrich sequentially (fault-isolated; clone context to avoid cross-route mutation)
        enriched: list[InternalEvent] = []
        for event in filtered:
            current = event.model_copy(update={"context": dict(event.context)})
            if sources_map and "sources" not in current.context:
                current.context["sources"] = sources_map
            if camp_ctx is not None:
                current.context["campaign"] = camp_ctx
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

        # Apply route-level post_mode & update_key defaults
        anchor = enriched[-1]
        for msg in messages:
            if msg.post_mode == "create" and route.post_mode == "update_or_create":
                msg.post_mode = "update_or_create"
            if not msg.update_key and route.update_key:
                msg.update_key = _render_update_key(
                    route.update_key, route_id=route_id, event=anchor
                )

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
            pre_receipts.append(
                DeliveryReceipt(destination_id=f"group:{gid}", success=False, error=err)
            )
        for dest_id in destination_ids:
            dest_cfg = self._destinations.get(dest_id)
            if dest_cfg is None:
                err = f"Unknown destination '{dest_id}'"
                logger.warning("Route '%s' references unknown destination '%s'", route_id, dest_id)
                for _msg in messages:
                    pre_receipts.append(
                        DeliveryReceipt(destination_id=dest_id, success=False, error=err)
                    )
                continue
            if not dest_cfg.enabled:
                continue
            sink = self._registry.sinks.get(dest_cfg.plugin)
            if sink is None:
                err = f"Unknown or unavailable sink plugin '{dest_cfg.plugin}'"
                logger.warning("Destination '%s': %s", dest_id, err)
                for msg in messages:
                    receipt = DeliveryReceipt(destination_id=dest_id, success=False, error=err)
                    pre_receipts.append(receipt)
                    if self._retry_enabled:
                        await self._enqueue_failure(
                            route_id=route_id,
                            dest_id=dest_id,
                            msg=msg,
                            events=events,
                            error=err,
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
    ) -> None:
        try:
            delay = compute_retry_delay(1, self._retry_backoff_seconds)
            next_retry_at = (
                (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                if self._retry_max_attempts > 1
                else None
            )
            update_key = msg.update_key if msg.post_mode == "update_or_create" else None
            await self._state.enqueue_delivery_retry(
                route_id=route_id or "manual",
                destination_id=dest_id,
                message_dict=msg.model_dump(mode="json"),
                error=_sanitize_error_text(error or "Delivery failed"),
                max_attempts=self._retry_max_attempts,
                next_retry_at=next_retry_at,
                events=[e.model_dump(mode="json") for e in events] if events else None,
                update_key=update_key,
                revision=revision,
            )
        except Exception:
            logger.exception(
                "Failed to persist failed delivery to retry outbox (destination=%s)", dest_id
            )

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
            )
        if not dest_cfg.enabled:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Destination '{destination_id}' is disabled",
            )
        sink = self._registry.sinks.get(dest_cfg.plugin)
        if sink is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Unknown sink plugin '{dest_cfg.plugin}'",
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
        idem_owner = f"idempotency:{dest_id}"
        reserved_idem = False
        if msg.idempotency_key:
            reserved_idem = await self._state.reserve_idempotency_key(
                idem_owner, msg.idempotency_key
            )
            if not reserved_idem:
                logger.debug(
                    "Skipping duplicate outbound message (destination=%s, idempotency_key=%s)",
                    dest_id,
                    msg.idempotency_key,
                )
                return DeliveryReceipt(destination_id=dest_id, success=True, updated=False)

        effective_revision = revision
        if (
            effective_revision is None
            and msg.post_mode == "update_or_create"
            and msg.update_key
        ):
            try:
                effective_revision = await self._state.next_update_revision(
                    dest_id, msg.update_key
                )
            except Exception:
                logger.warning(
                    "Failed to allocate update revision (destination=%s, update_key=%s)",
                    dest_id,
                    msg.update_key,
                    exc_info=True,
                )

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
                destination_id=dest_id, success=False, error=_sanitize_error_text(str(exc))
            )

        if receipt.success:
            # Post-acceptance bookkeeping is strictly isolated so an already-accepted
            # external send is never turned into a failed receipt or duplicate retry.
            if msg.idempotency_key:
                try:
                    await self._state.mark_event_seen(idem_owner, msg.idempotency_key)
                except Exception:
                    logger.warning(
                        "Post-delivery idempotency bookkeeping failed "
                        "(destination=%s, idempotency_key=%s)",
                        dest_id,
                        msg.idempotency_key,
                        exc_info=True,
                    )
            if msg.post_mode == "update_or_create" and msg.update_key:
                try:
                    await self._state.supersede_pending_update_key(
                        dest_id,
                        msg.update_key,
                        max_revision=effective_revision,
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

        if reserved_idem and msg.idempotency_key:
            try:
                await self._state.release_idempotency_key(idem_owner, msg.idempotency_key)
            except Exception:
                logger.warning(
                    "Failed to release idempotency reservation after failed delivery "
                    "(destination=%s, idempotency_key=%s)",
                    dest_id,
                    msg.idempotency_key,
                    exc_info=True,
                )

        if enqueue_on_failure and self._retry_enabled:
            await self._enqueue_failure(
                route_id=route_id,
                dest_id=dest_id,
                msg=msg,
                events=events,
                error=receipt.error or "Delivery failed",
                revision=effective_revision,
            )
        return receipt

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
