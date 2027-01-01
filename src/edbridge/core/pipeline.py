"""Route pipeline executor: Filter -> Enrich -> Format -> Post."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import fnmatch
import logging
import math
import time
from collections.abc import Callable, Collection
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
from edbridge.core.pipeline_helpers import (
    _event_provenance_targets,
    _render_update_key,
    _sanitize_error_string_raw,
    _sanitize_error_text,
    _UpdateKeyStream,
    compute_retry_delay,
    normalize_update_key,
    redact_structured_data,
)
from edbridge.core.pipeline_simulator import PipelineSimulatorMixin
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import (
    BatchAlreadyConsumedError,
    StateStore,
    _run_cleanup_shielded,
    is_non_retryable_delivery,
)
from edbridge.core.targets import TargetRegistry
from edbridge.core.templates import (
    TemplateBudgetExceededError,
    TemplateFormatter,
    template_uses_batch_context,
)

__all__ = [
    "Pipeline",
    "_UpdateKeyStream",
    "_event_provenance_targets",
    "_render_update_key",
    "_sanitize_error_string_raw",
    "_sanitize_error_text",
    "compute_retry_delay",
    "normalize_update_key",
    "redact_structured_data",
]

logger = logging.getLogger(__name__)


class Pipeline(PipelineSimulatorMixin):
    """Executes Filter -> Enrich -> Format -> Outbox -> Send with fault isolation.

    Wave 7 delivery model (outbox-first, single sender):

    * Every outbound intent is written to the durable outbox **before** any external call,
      in the same transaction that consumes buffered inputs.
    * Exactly one code path (:meth:`send_claimed`) talks to sinks, and only for rows it has
      claimed. Live runs, the retry worker and operator retries all go through it.
    * Pending updates for the same ``(destination, update_key)`` coalesce in the outbox and
      are never in flight concurrently, so the newest content always wins.
    * An ambiguous **create** becomes ``uncertain`` for operator reconciliation; an
      ambiguous **edit** of an existing message is safe to repeat and is retried.
    """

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
        active_deliveries: set[str] | None = None,
        lease_seconds: float = 300.0,
        on_delivery_finished: Callable[[], None] | None = None,
        on_execution_finished: Callable[[ExecutionResult], None] | None = None,
        coordinator: Any = None,
    ) -> None:
        del coordinator  # accepted for backwards compatibility; no longer used
        self._registry = registry
        self._targets = targets
        self._destinations = destinations
        self._destination_groups = destination_groups or {}
        self._campaigns = campaigns or {}
        self._state = state
        self._retry_enabled = bool(retry_enabled)
        self._retry_max_attempts = max(1, int(retry_max_attempts))
        self._retry_backoff_seconds = list(retry_backoff_seconds or [30, 120, 600])
        # Delivery IDs currently executing in this process (shared with BridgeApp so stale
        # lease recovery never touches an in-flight send).
        self._active_deliveries: set[str] = (
            active_deliveries if active_deliveries is not None else set()
        )
        self._lease_seconds = max(1.0, float(lease_seconds))
        self._on_delivery_finished = on_delivery_finished
        self._on_execution_finished = on_execution_finished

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

    def is_campaign_blocked(
        self,
        route_id: str,
        route: RouteEntryConfig,
        *,
        trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN,
    ) -> bool:
        """Return True if the route's owning campaign is disabled for this trigger mode."""
        _cid, camp = self._find_campaign(route_id, route)
        return camp is not None and not camp.enabled and trigger_mode != TriggerMode.MANUAL

    def _compute_exec_target_scope(
        self,
        route: RouteEntryConfig,
        camp: CampaignConfig | None,
        allowed_targets_override: Collection[str] | None = None,
    ) -> tuple[frozenset[str] | None, bool]:
        """Compute immutable execution target scope as campaign ∩ route ∩ caller targets."""
        scope_sets: list[set[str]] = []
        if camp is not None:
            scope_sets.append(set(camp.targets))
        route_bound_targets = (
            set(route.targets) | set(route.poll_targets)
            if (route.targets or route.poll_targets)
            else None
        )
        if route_bound_targets is not None:
            scope_sets.append(route_bound_targets)
        if allowed_targets_override is not None:
            scope_sets.append(set(allowed_targets_override))
        allow_targetless = route_bound_targets is None and (camp is None or not camp.targets)
        if not scope_sets:
            return None, allow_targetless
        inter = set(scope_sets[0])
        for s in scope_sets[1:]:
            inter.intersection_update(s)
        return frozenset(inter), allow_targetless

    def matches_event(
        self,
        route: RouteEntryConfig,
        event: InternalEvent,
        *,
        raise_on_error: bool = False,
    ) -> bool:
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

        if route.custom_filters:
            try:
                extra_isolated = copy.deepcopy(route.filters.extra)
            except Exception as exc:
                logger.warning(
                    "Failed to copy custom filter config on event '%s': %s",
                    event.event_id,
                    _sanitize_error_text(str(exc)),
                )
                if raise_on_error:
                    raise
                return False
            for filter_name in route.custom_filters:
                custom = self._registry.filters.get(filter_name)
                if custom is None:
                    logger.warning("Unknown custom filter '%s' on route", filter_name)
                    continue
                try:
                    ev_copy = event.model_copy(deep=True)
                    cfg_copy = copy.deepcopy(extra_isolated)
                    if not custom.matches(ev_copy, config=cfg_copy):
                        return False
                except Exception as exc:
                    logger.warning(
                        "Custom filter '%s' failed on event '%s': %s",
                        filter_name,
                        event.event_id,
                        _sanitize_error_text(str(exc)),
                    )
                    if raise_on_error:
                        raise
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
        consume_buffer: tuple[str, list[int]] | None = None,
        allowed_targets_override: frozenset[str] | None = None,
    ) -> ExecutionResult:
        """Run a route. ``consume_buffer=(route_id, row_ids)`` deletes those buffered input
        rows in the same transaction that records the outbound intents."""
        started = time.perf_counter()
        events_in = len(events)

        camp_id, camp = self._find_campaign(route_id, route)
        recorded_cid = camp_id or ""
        in_targets = sorted({t for e in events for t in _event_provenance_targets(e)})

        async def _complete(
            res: ExecutionResult, *, targets: Collection[str] | None
        ) -> ExecutionResult:
            if dry_run:
                return res
            return await self._finish(res, campaign_id=recorded_cid, targets=targets)

        if camp is not None and not camp.enabled and trigger_mode != TriggerMode.MANUAL:
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=0,
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=in_targets,
            )

        # Compute immutable execution target scope as the intersection of campaign, route,
        # and caller target restrictions so enrichment and execution stay strictly within scope.
        allowed_exec_targets, allow_targetless = self._compute_exec_target_scope(
            route, camp, allowed_targets_override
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
        if allowed_exec_targets is not None:
            filtered = [
                e
                for e in filtered
                if (e.target_id in allowed_exec_targets if e.target_id else allow_targetless)
            ]

        if not filtered:
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=0,
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=in_targets,
            )

        filtered_targets = sorted({t for e in filtered for t in _event_provenance_targets(e)})

        # Attach combined multi-source lookup & campaign context for templates
        sources_map: dict[str, Any] = {}
        try:
            for ev in filtered:
                if ev.target_id:
                    sources_map[ev.target_id] = ev.model_dump(mode="json")
        except Exception as exc:
            logger.exception("Failed to serialize source map for route '%s'", route_id)
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=_sanitize_error_text(str(exc)),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=filtered_targets,
            )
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
        contributing_targets: set[str] = set(filtered_targets)
        enriched: list[InternalEvent] = []
        for event in filtered:
            try:
                current = event.model_copy(deep=True)
                if sources_map and "sources" not in current.context:
                    current.context["sources"] = copy.deepcopy(sources_map)
                if camp_ctx is not None:
                    current.context["campaign"] = copy.deepcopy(camp_ctx)
            except Exception as exc:
                logger.exception("Failed to copy event for route '%s'", route_id)
                return await _complete(
                    ExecutionResult(
                        route_id=route_id,
                        trigger_mode=trigger_mode,
                        status="error",
                        events_in=events_in,
                        events_filtered=len(filtered),
                        error=_sanitize_error_text(str(exc)),
                        triggered_by=triggered_by,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                    ),
                    targets=filtered_targets,
                )
            event_prov = _event_provenance_targets(current)
            for pt in event_prov:
                contributing_targets.add(pt)
            for provider_name in route.enrichers:
                provider = self._registry.providers.get(provider_name)
                if provider is None:
                    logger.warning(
                        "Route '%s' references unknown enricher '%s'", route_id, provider_name
                    )
                    continue
                orig_target_id = current.target_id
                try:
                    candidate = current.model_copy(deep=True)
                    if allowed_exec_targets is not None:
                        candidate.metadata["_strict_target_scope"] = True
                        candidate.metadata["_allowed_targets"] = set(allowed_exec_targets)
                    returned = await provider.enrich(candidate)
                    if not isinstance(returned, InternalEvent):
                        raise TypeError(
                            f"Enricher '{provider_name}' returned {type(returned).__name__}"
                        )
                    if allowed_exec_targets is not None:
                        returned.metadata.pop("_strict_target_scope", None)
                        returned.metadata.pop("_allowed_targets", None)
                        if (
                            returned.target_id != orig_target_id
                            and (
                                not returned.target_id
                                or returned.target_id not in allowed_exec_targets
                            )
                        ):
                            raise ValueError(
                                f"Enricher '{provider_name}' changed target_id outside scope"
                            )
                    for pt in _event_provenance_targets(returned):
                        if pt not in event_prov:
                            event_prov.append(pt)
                        contributing_targets.add(pt)
                    current = returned
                except Exception:
                    logger.exception(
                        "Enricher '%s' failed for route '%s' event '%s'",
                        provider_name,
                        route_id,
                        current.event_id,
                    )
            for pt in _event_provenance_targets(current):
                if pt not in event_prov:
                    event_prov.append(pt)
                contributing_targets.add(pt)
            if len(event_prov) > 1 or any(pt != current.target_id for pt in event_prov):
                current.metadata["_provenance_targets"] = list(event_prov)
            enriched.append(current)

        run_targets = sorted(contributing_targets)

        # Format
        formatter = self._registry.formatters.get(route.formatter)
        if formatter is None:
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=f"Unknown formatter '{route.formatter}'",
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )

        try:
            if len(enriched) == 1:
                messages = formatter.format_event(enriched[0])
            else:
                messages = formatter.format_batch(enriched)
        except TemplateBudgetExceededError as exc:
            logger.warning(
                "Formatter '%s' hit batch budget on route '%s': %s",
                route.formatter,
                route_id,
                _sanitize_error_text(str(exc)),
            )
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=_sanitize_error_text(str(exc)),
                    triggered_by=triggered_by,
                    budget_exceeded=True,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )
        except Exception as exc:
            logger.exception("Formatter '%s' failed for route '%s'", route.formatter, route_id)
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=_sanitize_error_text(str(exc)),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )

        # Apply route-level post_mode and bounded collision-resistant update_key defaults
        anchor = enriched[-1]
        try:
            for msg in messages:
                if msg.post_mode == "create" and route.post_mode == "update_or_create":
                    msg.post_mode = "update_or_create"
                if not msg.update_key and route.update_key:
                    msg.update_key = _render_update_key(
                        route.update_key, route_id=route_id, event=anchor
                    )
                elif msg.update_key:
                    msg.update_key = normalize_update_key(msg.update_key)
        except Exception as exc:
            logger.exception("Update key normalization failed for route '%s'", route_id)
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    error=_sanitize_error_text(str(exc)),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )

        if not messages:
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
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

        # 1) Record every intent durably (and consume buffered inputs) in ONE transaction.
        dest_ids, missing_groups = self._resolve_destinations_with_errors(route)
        per_event_isolated = (
            isinstance(formatter, TemplateFormatter)
            and formatter.template.batch_mode == "per_event"
            and not template_uses_batch_context(formatter.template)
            and not route.update_key
            and len(messages) == len(enriched)
        )
        entries = self._build_outbox_entries(
            route_id,
            dest_ids,
            missing_groups,
            messages,
            enriched,
            campaign_id=recorded_cid,
            per_event_only=per_event_isolated,
        )
        try:
            results = await self._state.enqueue_outbound(
                [e for e, _ in entries], consume_buffer=consume_buffer
            )
        except BatchAlreadyConsumedError:
            logger.info(
                "Skipping route '%s' flush: buffered input rows were already consumed", route_id
            )
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="skipped",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    messages_out=0,
                    error="Buffered events already consumed by another flush",
                    triggered_by=triggered_by,
                    outbox_recorded=False,
                    buffer_already_consumed=True,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )
        except Exception as exc:
            logger.exception("Failed to record outbound intents for route '%s'", route_id)
            return await _complete(
                ExecutionResult(
                    route_id=route_id,
                    trigger_mode=trigger_mode,
                    status="error",
                    events_in=events_in,
                    events_filtered=len(filtered),
                    messages_out=len(messages),
                    error=_sanitize_error_text(f"Failed to record outbound intents: {exc}"),
                    triggered_by=triggered_by,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                ),
                targets=run_targets,
            )

        # 2) Send what we just recorded through the single sender.
        receipts = await self._send_recorded(entries, results)
        success_count = sum(1 for r in receipts if r.success)
        if not receipts:
            status = "skipped"
        elif success_count == len(receipts):
            status = "ok"
        elif success_count > 0:
            status = "partial"
        else:
            status = "error"

        return await _complete(
            ExecutionResult(
                route_id=route_id,
                trigger_mode=trigger_mode,
                status=status,
                events_in=events_in,
                events_filtered=len(filtered),
                messages_out=len(messages),
                receipts=receipts,
                error=None
                if status in ("ok", "partial", "skipped")
                else "; ".join(r.error or "delivery failed" for r in receipts if not r.success),
                triggered_by=triggered_by,
                outbox_recorded=True,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            ),
            targets=run_targets,
        )

    async def record_budget_dead_letter(
        self,
        route_id: str,
        route: RouteEntryConfig,
        event: InternalEvent,
        error: str,
        *,
        consume_buffer: tuple[str, list[int]],
    ) -> bool:
        """Durably dead-letter one unrenderable oversized event and consume its buffer row."""
        camp_id, _ = self._find_campaign(route_id, route)
        recorded_cid = camp_id or ""
        dest_ids, missing_groups = self._resolve_destinations_with_errors(route)
        safe_err = _sanitize_error_text(error or "Template budget exceeded")
        target_dests: list[str] = [
            did
            for did in dest_ids
            if (cfg := self._destinations.get(did)) is not None and cfg.enabled
        ]
        target_dests.extend(f"group:{gid}" for gid in missing_groups)
        if not target_dests:
            target_dests = ["dead_letter:budget"]
        ev_dump = [event.model_dump(mode="json")]
        entries = [
            {
                "route_id": route_id or "manual",
                "campaign_id": recorded_cid,
                "destination_id": did,
                "message": {
                    "title": "Template budget exceeded",
                    "description": safe_err,
                    "extensions": {
                        "non_retryable": True,
                        "reason": "template_budget_exceeded",
                    },
                },
                "events": ev_dump,
                "status": "dead_letter",
                "attempts": 1,
                "max_attempts": 1,
                "error": safe_err,
            }
            for did in target_dests
        ]
        try:
            await self._state.enqueue_outbound(entries, consume_buffer=consume_buffer)
            return True
        except BatchAlreadyConsumedError:
            return True
        except Exception:
            logger.exception("Failed to dead-letter oversized event for route '%s'", route_id)
            return False

    # --- Outbox recording ---

    def _build_outbox_entries(
        self,
        route_id: str,
        destination_ids: list[str],
        missing_groups: list[str],
        messages: list[OutboundMessage],
        events: list[InternalEvent],
        *,
        max_attempts_override: int | None = None,
        campaign_id: str | None = None,
        per_event_only: bool = False,
    ) -> list[tuple[dict[str, Any], str]]:
        """Return ``(outbox_entry, destination_label)`` for every intended delivery.

        When *per_event_only* is True and ``len(messages) == len(events)``, each message
        records strictly ``[events[i]]`` instead of duplicating all ``N`` batch events onto
        every outbox row (eliminating ``O(N^2)`` JSON/SQLite/validation fan-out).
        """
        events_json = [e.model_dump(mode="json") for e in events] if events else None
        isolate = bool(per_event_only and events_json is not None and len(messages) == len(events))
        if max_attempts_override is not None:
            max_attempts = max(1, int(max_attempts_override))
        else:
            max_attempts = self._retry_max_attempts if self._retry_enabled else 1
        out: list[tuple[dict[str, Any], str]] = []

        def _events_for_idx(idx: int) -> list[dict[str, Any]] | None:
            if not events_json:
                return None
            return [events_json[idx]] if isolate else events_json

        def _entry(
            dest: str,
            msg: OutboundMessage,
            *,
            ev_payload: list[dict[str, Any]] | None = None,
            error: str | None = None,
        ) -> None:
            out.append(
                (
                    {
                        "route_id": route_id or "manual",
                        "campaign_id": campaign_id,
                        "destination_id": dest,
                        "message": msg.model_dump(mode="json"),
                        "events": ev_payload,
                        "status": "dead_letter" if error else "pending",
                        "attempts": 1 if error else 0,
                        "max_attempts": 1 if error else max_attempts,
                        "error": _sanitize_error_text(error) if error else None,
                    },
                    dest,
                )
            )

        for gid in missing_groups:
            err = f"Unknown destination group '{gid}'"
            logger.warning("Route '%s': %s", route_id, err)
            for idx, msg in enumerate(messages):
                _entry(f"group:{gid}", msg, ev_payload=_events_for_idx(idx), error=err)
        for dest_id in destination_ids:
            dest_cfg = self._destinations.get(dest_id)
            if dest_cfg is None:
                err = f"Unknown destination '{dest_id}'"
                logger.warning("Route '%s' references unknown destination '%s'", route_id, dest_id)
                for idx, msg in enumerate(messages):
                    _entry(dest_id, msg, ev_payload=_events_for_idx(idx), error=err)
                continue
            if not dest_cfg.enabled:
                continue
            for idx, msg in enumerate(messages):
                _entry(dest_id, msg, ev_payload=_events_for_idx(idx))
        return out

    async def _send_recorded(
        self,
        entries: list[tuple[dict[str, Any], str]],
        results: list[tuple[str | None, str]],
    ) -> list[DeliveryReceipt]:
        """Claim and send the rows just recorded; describe the rest by their durable status."""
        receipts: list[DeliveryReceipt | None] = [None] * len(entries)
        pending_idx: dict[str, int] = {}
        for idx, ((entry, dest), (did, status)) in enumerate(zip(entries, results, strict=True)):
            if status == "pending" and did:
                pending_idx[did] = idx
                continue
            receipts[idx] = self._receipt_for_status(dest, did, status, entry.get("error"))

        if pending_idx:
            try:
                claimed = await self._state.claim_due_deliveries(
                    delivery_ids=list(pending_idx),
                    limit=len(pending_idx),
                    lease_seconds=self._lease_seconds,
                    first_attempts_only=not self._retry_enabled,
                )
            except Exception:
                logger.exception("Failed claiming freshly recorded deliveries")
                claimed = []
            sent = await asyncio.gather(*(self.send_claimed(item) for item in claimed))
            for item, receipt in zip(claimed, sent, strict=True):
                receipts[pending_idx.pop(str(item["delivery_id"]))] = receipt
            # Rows we could not claim (an update for the same key is in flight, a rate-limit
            # deadline is still in the future, or retries are disabled for an already-attempted
            # duplicate row) stay queued for the outbox worker / operator.
            unclaimed_error = (
                "Queued behind an in-flight or rate-limited delivery"
                if self._retry_enabled
                else (
                    "Pending retry skipped because automatic retries are disabled, "
                    "or queued behind an in-flight or rate-limited delivery"
                )
            )
            for did, idx in pending_idx.items():
                receipts[idx] = DeliveryReceipt(
                    destination_id=entries[idx][1],
                    success=False,
                    error=unclaimed_error,
                    disposition="retry_queued",
                    delivery_id=did,
                )
        return [r for r in receipts if r is not None]

    @staticmethod
    def _receipt_for_status(
        dest: str, did: str | None, status: str, error: str | None
    ) -> DeliveryReceipt:
        if status == "delivered":
            return DeliveryReceipt(
                destination_id=dest, success=True, disposition="accepted", delivery_id=did
            )
        if status == "dead_letter":
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error=error or "Delivery dead-lettered",
                disposition="dead_lettered",
                delivery_id=did,
            )
        if status == "uncertain":
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="Delivery outcome is uncertain; operator reconciliation required",
                disposition="uncertain",
                delivery_id=did,
            )
        if status == "dismissed":
            return DeliveryReceipt(
                destination_id=dest,
                success=True,
                superseded=True,
                disposition="accepted",
                delivery_id=did,
            )
        return DeliveryReceipt(
            destination_id=dest,
            success=False,
            error=f"Delivery already {status}",
            disposition="retry_queued",
            delivery_id=did,
        )

    async def deliver_single(
        self,
        destination_id: str,
        msg: OutboundMessage,
        *,
        events: list[InternalEvent] | None = None,
        route_id: str = "manual",
        max_attempts: int | None = None,
    ) -> DeliveryReceipt:
        """Record one outbound message in the outbox and send it through the single sender."""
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
        entries = self._build_outbox_entries(
            route_id,
            [destination_id],
            [],
            [msg],
            list(events or []),
            max_attempts_override=max_attempts,
        )
        try:
            results = await self._state.enqueue_outbound([e for e, _ in entries])
        except Exception as exc:
            logger.exception("Failed to record outbound intent (destination=%s)", destination_id)
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=_sanitize_error_text(f"Failed to record outbound intent: {exc}"),
                disposition="unresolved",
            )
        receipts = await self._send_recorded(entries, results)
        return receipts[0]

    # --- The single sender ---

    async def _get_posted_message_id(self, dest_id: str, msg: OutboundMessage) -> str | None:
        """Return the currently recorded external message ID for an updateable message."""
        if msg.post_mode != "update_or_create" or not msg.update_key:
            return None
        try:
            posted = await self._state.get_posted_message(dest_id, msg.update_key)
        except Exception:
            logger.debug("Posted-message lookup failed (destination=%s)", dest_id, exc_info=True)
            return None
        if not posted:
            return None
        if isinstance(posted, dict):
            msg_id = posted.get("message_id")
            return str(msg_id) if msg_id else None
        return str(posted)

    async def _lease_heartbeat(self, delivery_id: str, owner: str, generation: int) -> None:
        interval = max(1.0, self._lease_seconds / 3.0)
        while True:
            await asyncio.sleep(interval)
            try:
                if not await self._state.renew_delivery_lease(
                    delivery_id,
                    lease_owner=owner,
                    lease_generation=generation,
                    lease_seconds=self._lease_seconds,
                ):
                    return
            except Exception:
                logger.debug("Lease renewal failed for delivery %s", delivery_id, exc_info=True)

    async def send_claimed(self, item: dict[str, Any]) -> DeliveryReceipt:
        """Send one **claimed** outbox row to its sink and record the outcome durably.

        This is the only code path that calls ``sink.send``.
        """
        did = str(item["delivery_id"])
        dest_id = str(item["destination_id"])
        owner = str(item.get("lease_owner") or self._state.worker_id)
        gen = int(item.get("lease_generation") or 0)
        fence = {"lease_owner": owner, "lease_generation": gen}
        self._active_deliveries.add(did)
        hb_task = asyncio.create_task(
            self._lease_heartbeat(did, owner, gen), name=f"delivery-lease:{did}"
        )
        entered_send = False
        initial_posted_id: str | None = None
        msg: OutboundMessage | None = None
        try:
            if is_non_retryable_delivery(item):
                err = "This diagnostic dead-letter record is not retryable"
                recorded = False
                try:
                    recorded = await self._state.mark_delivery_retry_failed(
                        did,
                        error=err,
                        attempts=max(1, int(item.get("attempts") or 0)),
                        next_retry_at=None,
                        dead_letter=True,
                        **fence,
                    )
                except Exception:
                    logger.exception("Failed dead-lettering non-retryable delivery %s", did)
                return DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error=err,
                    disposition="dead_lettered" if recorded else "unresolved",
                    delivery_id=did,
                )

            try:
                msg = OutboundMessage.model_validate(item["message"])
                events = [InternalEvent.model_validate(e) for e in item.get("events") or []]
            except Exception as exc:
                err = f"Corrupt queued message: {exc}"
                recorded = False
                try:
                    recorded = await self._state.mark_delivery_retry_failed(
                        did,
                        error=err,
                        attempts=int(item.get("attempts") or 0) + 1,
                        next_retry_at=None,
                        dead_letter=True,
                        **fence,
                    )
                except Exception:
                    logger.exception("Failed dead-lettering corrupt delivery %s", did)
                return DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error=err,
                    disposition="dead_lettered" if recorded else "unresolved",
                    delivery_id=did,
                )

            dest_cfg = self._destinations.get(dest_id)
            sink = self._registry.sinks.get(dest_cfg.plugin) if dest_cfg is not None else None
            if dest_cfg is None or not dest_cfg.enabled or sink is None:
                if dest_cfg is None:
                    err = f"Unknown destination '{dest_id}'"
                elif not dest_cfg.enabled:
                    err = f"Destination '{dest_id}' is disabled"
                else:
                    err = f"Unknown or unavailable sink plugin '{dest_cfg.plugin}'"
                receipt = DeliveryReceipt(
                    destination_id=dest_id, success=False, error=err, disposition="unresolved"
                )
                return await self._record_failure(item, receipt, fence)

            initial_posted_id = await self._get_posted_message_id(dest_id, msg)
            if not await self._state.mark_delivery_sending(did, **fence):
                return DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error="Delivery lease lost before external send",
                    disposition="unresolved",
                    delivery_id=did,
                )
            entered_send = True
            try:
                receipt = await sink.send(
                    msg, destination_id=dest_id, settings=dest_cfg.settings, events=events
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
                    error=_sanitize_error_text(str(exc) or type(exc).__name__),
                    disposition="unresolved",
                )

            if receipt.success:
                try:
                    await self._state.mark_delivery_delivered(did, **fence)
                except Exception:
                    # The send was accepted externally. Stale-lease recovery will reconcile this
                    # row (edit -> safe retry, create -> uncertain); never report failure here.
                    logger.warning(
                        "Delivery %s accepted but mark_delivery_delivered failed",
                        did,
                        exc_info=True,
                    )
                return receipt.model_copy(update={"disposition": "accepted", "delivery_id": did})

            if receipt.disposition == "uncertain":
                # Decide edit vs create from the ACTUAL operation attempted by the sink.
                # A PATCH 404 -> fallback POST reports operation="create" (and deletes the stale
                # posted_messages mapping before POSTing) so an ambiguous create NEVER auto-retries.
                if receipt.operation == "create":
                    treat_as_edit = False
                elif receipt.operation == "edit":
                    treat_as_edit = True
                else:
                    treat_as_edit = (
                        initial_posted_id is not None
                        and (await self._get_posted_message_id(dest_id, msg)) == initial_posted_id
                    )
                if not treat_as_edit:
                    err_txt = receipt.error or "Delivery outcome is uncertain"
                    try:
                        recorded = await self._state.mark_delivery_uncertain(
                            did, error=err_txt, **fence
                        )
                    except Exception:
                        logger.exception("Failed marking delivery %s uncertain", did)
                        recorded = False
                    return receipt.model_copy(
                        update={
                            "disposition": "uncertain" if recorded else "unresolved",
                            "delivery_id": did,
                        }
                    )

            return await self._record_failure(item, receipt, fence)
        except asyncio.CancelledError:
            if entered_send:
                err_txt = "Delivery cancelled while in flight; external outcome uncertain"
                try:
                    still_same_edit = False
                    if initial_posted_id is not None and msg is not None:
                        cur_id = await _run_cleanup_shielded(
                            self._get_posted_message_id(dest_id, msg)
                        )
                        still_same_edit = cur_id == initial_posted_id
                    if still_same_edit:
                        await _run_cleanup_shielded(
                            self._state.mark_delivery_retry_failed(
                                did,
                                error=err_txt,
                                attempts=int(item.get("attempts") or 0) + 1,
                                next_retry_at=datetime.now(UTC).isoformat(),
                                dead_letter=False,
                                **fence,
                            )
                        )
                    else:
                        await _run_cleanup_shielded(
                            self._state.mark_delivery_uncertain(did, error=err_txt, **fence)
                        )
                except BaseException:
                    logger.warning(
                        "Failed recording cancelled delivery %s; lease recovery will reconcile",
                        did,
                        exc_info=True,
                    )
            else:
                try:
                    await _run_cleanup_shielded(
                        self._state.mark_delivery_retry_failed(
                            did,
                            error="Delivery cancelled before external send",
                            attempts=int(item.get("attempts") or 0),
                            next_retry_at=datetime.now(UTC).isoformat(),
                            dead_letter=False,
                            **fence,
                        )
                    )
                except BaseException:
                    logger.warning("Failed releasing cancelled delivery %s", did, exc_info=True)
            raise
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            self._active_deliveries.discard(did)
            if item.get("update_key") and self._on_delivery_finished is not None:
                with contextlib.suppress(Exception):
                    self._on_delivery_finished()

    async def _record_failure(
        self, item: dict[str, Any], receipt: DeliveryReceipt, fence: dict[str, Any]
    ) -> DeliveryReceipt:
        """Return a definitely-failed (or safely repeatable) send to the queue with backoff."""
        did = str(item["delivery_id"])
        attempts = int(item.get("attempts") or 0) + 1
        max_attempts = max(1, int(item.get("max_attempts") or 1))
        dead_letter = item.get("previous_status") == "dead_letter" or attempts >= max_attempts
        now_dt = datetime.now(UTC)
        safe_retry_after = 0.0
        if receipt.retry_after_seconds is not None:
            try:
                parsed_ra = float(receipt.retry_after_seconds)
                if math.isfinite(parsed_ra) and parsed_ra > 0.0:
                    safe_retry_after = min(parsed_ra, 86_400.0)
            except (TypeError, ValueError):
                safe_retry_after = 0.0
        rate_limit_until = (
            (now_dt + timedelta(seconds=safe_retry_after)).isoformat()
            if safe_retry_after > 0.0
            else None
        )
        next_retry_at = None
        if not dead_letter:
            delay = max(
                float(compute_retry_delay(attempts, self._retry_backoff_seconds)),
                safe_retry_after,
            )
            next_retry_at = (now_dt + timedelta(seconds=delay)).isoformat()
        err = receipt.error or "Delivery failed"
        recorded = False
        try:
            recorded = await self._state.mark_delivery_retry_failed(
                did,
                error=_sanitize_error_text(err),
                attempts=attempts,
                next_retry_at=next_retry_at,
                dead_letter=dead_letter,
                rate_limit_until=rate_limit_until,
                return_status=True,
                **fence,
            )
        except Exception:
            logger.exception("Failed recording delivery failure for %s", did)
        if not recorded:
            logger.warning(
                "Delivery failure state was not durably recorded for %s (lease lost or DB error)",
                did,
            )
            return receipt.model_copy(
                update={
                    "success": False,
                    "disposition": "unresolved",
                    "delivery_id": did,
                }
            )
        if recorded == "dismissed":
            return receipt.model_copy(
                update={
                    "success": True,
                    "superseded": True,
                    "disposition": "accepted",
                    "delivery_id": did,
                    "error": None,
                }
            )
        if dead_letter:
            logger.warning(
                "Delivery moved to dead-letter queue after %d/%d attempts: "
                "delivery_id=%s destination=%s error=%s",
                attempts,
                max_attempts,
                did,
                item.get("destination_id"),
                err,
            )
        return receipt.model_copy(
            update={
                "success": False,
                "disposition": "dead_lettered" if dead_letter else "retry_queued",
                "delivery_id": did,
            }
        )

    async def _finish(
        self,
        result: ExecutionResult,
        *,
        campaign_id: str | None = None,
        targets: Collection[str] | None = None,
    ) -> ExecutionResult:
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
                campaign_id=campaign_id,
                targets=targets,
                created_at=result.timestamp.isoformat(),
            )
        except Exception:
            logger.exception("Failed to persist run history for route '%s'", result.route_id)
        if self._on_execution_finished is not None:
            with contextlib.suppress(Exception):
                self._on_execution_finished(result)
        return result
