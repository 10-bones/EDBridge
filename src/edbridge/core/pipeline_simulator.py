"""Route match diagnostics and dry-run simulator mixin for Pipeline."""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import logging
import time
from collections.abc import Callable
from typing import Any

from edbridge.core.config import (
    CampaignConfig,
    RouteEntryConfig,
)
from edbridge.core.events import (
    InternalEvent,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.manifest import DestinationFormatSpec, evaluate_message_against_format
from edbridge.core.markup import render_discord, render_plain
from edbridge.core.pipeline_helpers import (
    _MAX_SIMULATE_DIAG_WARNINGS,
    _MAX_SIMULATE_FIT_EVAL,
    _MAX_SIMULATE_PREVIEW_MESSAGES,
    _render_update_key,
    _sanitize_error_text,
    normalize_update_key,
)
from edbridge.core.templates import (
    build_message_previews,
)

logger = logging.getLogger("edbridge.core.pipeline")


class PipelineSimulatorMixin:
    """Read-only match diagnosis and 4-stage dry-run route simulation."""

    def diagnose_match(
        self,
        route: RouteEntryConfig,
        event: InternalEvent,
        *,
        trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN,
        apply_filters: bool = True,
        allowed_targets: set[str] | None = None,
        camp: CampaignConfig | None = None,
    ) -> dict[str, Any]:
        """Evaluate every filter rule against an event and return per-rule pass/fail diagnostics."""
        checks: list[dict[str, Any]] = []
        filter_error: str | None = None

        if apply_filters:
            if route.targets:
                ok = bool(event.target_id and event.target_id in route.targets)
                checks.append(
                    {
                        "name": "targets",
                        "passed": ok,
                        "detail": (
                            f"target_id '{event.target_id}' is bound to this route"
                            if ok
                            else (
                                f"target_id={event.target_id!r} not in route targets "
                                f"{route.targets}"
                            )
                        ),
                    }
                )
            else:
                checks.append(
                    {
                        "name": "targets",
                        "passed": True,
                        "detail": "Any target allowed (no target restriction configured)",
                    }
                )

            if route.filters.event_types:
                matched_pat = next(
                    (
                        pat
                        for pat in route.filters.event_types
                        if fnmatch.fnmatchcase(event.event_type, pat)
                    ),
                    None,
                )
                checks.append(
                    {
                        "name": "event_types",
                        "passed": matched_pat is not None,
                        "detail": (
                            f"event_type '{event.event_type}' matched pattern '{matched_pat}'"
                            if matched_pat is not None
                            else (
                                f"event_type '{event.event_type}' did not match "
                                f"{route.filters.event_types}"
                            )
                        ),
                    }
                )

            if route.filters.has_traits:
                present = {k for k, v in event.traits.items() if v is not None}
                missing = sorted(set(route.filters.has_traits) - present)
                checks.append(
                    {
                        "name": "has_traits",
                        "passed": not missing,
                        "detail": (
                            f"All required traits present: {', '.join(route.filters.has_traits)}"
                            if not missing
                            else f"Missing required trait(s): {', '.join(missing)}"
                        ),
                    }
                )

            if route.filters.extends_type:
                ok = self._registry.types.is_subtype(
                    event.event_type, route.filters.extends_type
                )
                checks.append(
                    {
                        "name": "extends_type",
                        "passed": ok,
                        "detail": (
                            f"'{event.event_type}' extends '{route.filters.extends_type}'"
                            if ok
                            else (
                                f"'{event.event_type}' does not extend "
                                f"'{route.filters.extends_type}'"
                            )
                        ),
                    }
                )

            if route.filters.target_tags:
                if not event.target_id:
                    target = None
                    detail = "Event has no target_id to match target_tags"
                    overlap: list[str] = []
                elif allowed_targets is not None and event.target_id not in allowed_targets:
                    target = None
                    detail = f"Target '{event.target_id}' is not accessible"
                    overlap = []
                else:
                    target = self._targets.get(event.target_id)
                    overlap = (
                        sorted(set(route.filters.target_tags).intersection(target.tags))
                        if target is not None
                        else []
                    )
                    if target is None:
                        detail = f"Target '{event.target_id}' is not registered"
                    elif overlap:
                        detail = (
                            f"Target '{event.target_id}' matched tag(s): {', '.join(overlap)}"
                        )
                    else:
                        detail = (
                            f"Target '{event.target_id}' tags {list(target.tags)} do not overlap "
                            f"{route.filters.target_tags}"
                        )
                checks.append(
                    {
                        "name": "target_tags",
                        "passed": bool(overlap),
                        "detail": detail,
                    }
                )

            # Match live `matches_event()` short-circuiting and never pass live objects
            # directly to plugin custom filters (deep-copy event & filter config only if prior ok).
            prior_ok = all(c["passed"] for c in checks)
            ev_isolated: InternalEvent | None = None
            extra_isolated: dict[str, Any] = {}
            copy_err: str | None = None
            if prior_ok and route.custom_filters:
                try:
                    ev_isolated = event.model_copy(deep=True)
                    extra_isolated = copy.deepcopy(route.filters.extra)
                except Exception as exc:
                    copy_err = _sanitize_error_text(
                        f"Failed to isolate event/config for custom filters: {exc}"
                    )
                    filter_error = copy_err

            for filter_name in route.custom_filters:
                if not prior_ok:
                    checks.append(
                        {
                            "name": f"custom_filter:{filter_name}",
                            "passed": False,
                            "skipped": True,
                            "detail": (
                                f"Skipped '{filter_name}' because an earlier filter rule "
                                "did not match"
                            ),
                        }
                    )
                    continue
                if copy_err is not None or ev_isolated is None:
                    prior_ok = False
                    checks.append(
                        {
                            "name": f"custom_filter:{filter_name}",
                            "passed": False,
                            "error": True,
                            "detail": copy_err or "Failed to isolate filter inputs",
                        }
                    )
                    continue
                custom = self._registry.filters.get(filter_name)
                if custom is None:
                    checks.append(
                        {
                            "name": f"custom_filter:{filter_name}",
                            "passed": True,
                            "detail": (
                                f"Unknown custom filter '{filter_name}' (ignored at runtime)"
                            ),
                        }
                    )
                    continue
                try:
                    ok = bool(
                        custom.matches(
                            ev_isolated.model_copy(deep=True),
                            config=copy.deepcopy(extra_isolated),
                        )
                    )
                    checks.append(
                        {
                            "name": f"custom_filter:{filter_name}",
                            "passed": ok,
                            "detail": (
                                f"Custom filter '{filter_name}' matched"
                                if ok
                                else f"Custom filter '{filter_name}' rejected event"
                            ),
                        }
                    )
                    if not ok:
                        prior_ok = False
                except Exception as exc:
                    err_txt = _sanitize_error_text(
                        f"Custom filter '{filter_name}' raised error: {exc}"
                    )
                    filter_error = err_txt
                    prior_ok = False
                    checks.append(
                        {
                            "name": f"custom_filter:{filter_name}",
                            "passed": False,
                            "error": True,
                            "detail": err_txt,
                        }
                    )
        else:
            checks.append(
                {
                    "name": "filters",
                    "passed": True,
                    "detail": "Route filters bypassed (apply_filters=false)",
                }
            )

        allowed_exec_targets, allow_targetless = self._compute_exec_target_scope(
            route, camp, allowed_targets
        )
        if allowed_exec_targets is not None:
            in_scope = (
                event.target_id in allowed_exec_targets
                if event.target_id
                else allow_targetless
            )
            if not apply_filters or not in_scope:
                checks.append(
                    {
                        "name": "target_scope",
                        "passed": in_scope,
                        "detail": (
                            "Event target is within route/campaign scope"
                            if in_scope
                            else "Event target is outside route/campaign target binding"
                        ),
                    }
                )

        client_ok = self._allowed_by_client_options(route, event, trigger_mode)
        if trigger_mode == TriggerMode.MANUAL:
            client_detail = "Manual trigger bypasses auto_post / auto_record client flags"
        elif route.is_recorder:
            if "auto_record" in event.metadata:
                client_detail = (
                    f"Recorder route checked metadata.auto_record={event.metadata['auto_record']!r}"
                )
            else:
                client_detail = "Recorder route allowed (metadata.auto_record not set)"
        else:
            client_detail = (
                "Allowed by client metadata (auto_post is not false)"
                if client_ok
                else "Blocked by event metadata.auto_post=false"
            )
        checks.append(
            {
                "name": "client_options",
                "passed": client_ok,
                "detail": client_detail,
            }
        )

        return {
            "event_id": event.event_id,
            "event_type": event.event_type,
            "target_id": event.target_id,
            "matched": filter_error is None and all(c["passed"] for c in checks),
            "error": filter_error,
            "checks": checks,
        }

    async def simulate(
        self,
        route_id: str,
        route: RouteEntryConfig,
        events: list[InternalEvent],
        *,
        trigger_mode: TriggerMode = TriggerMode.EVENT_DRIVEN,
        apply_filters: bool = True,
        format_spec_resolver: Callable[[str], DestinationFormatSpec | None] | None = None,
        allowed_targets: set[str] | None = None,
        effective_campaign: tuple[str | None, CampaignConfig | None] | None = None,
        run_enrichers: bool = False,
        enricher_timeout_seconds: float = 10.0,
        total_enricher_budget_seconds: float = 25.0,
    ) -> dict[str, Any]:
        """Run a step-by-step dry-run simulation of a route without outbox/sink writes.

        Never writes to the durable outbox, never invokes sinks, and never triggers
        execution-finished side effects. Non-``preview_safe`` enrichers are skipped
        by default unless ``run_enrichers=True`` is explicitly requested.
        """
        started = time.perf_counter()
        events_in = len(events)

        if effective_campaign is not None:
            camp_id, camp = effective_campaign
        else:
            camp_id, camp = self._find_campaign(route_id, route)

        camp_blocked = camp is not None and not camp.enabled and trigger_mode != TriggerMode.MANUAL
        if camp is None:
            camp_detail = "No campaign gate (global route)"
        elif camp_blocked:
            camp_detail = (
                f"Campaign '{camp.name or camp_id}' is disabled "
                "(bypassed only by manual triggers)"
            )
        elif not camp.enabled and trigger_mode == TriggerMode.MANUAL:
            camp_detail = (
                f"Campaign '{camp.name or camp_id}' is disabled "
                "(bypassed by manual trigger)"
            )
        else:
            camp_detail = f"Campaign '{camp.name or camp_id}' is enabled"

        campaign_gate: dict[str, Any] = {
            "campaign_id": camp_id,
            "campaign_name": (camp.name or camp_id) if camp is not None else None,
            "enabled": camp.enabled if camp is not None else True,
            "passed": not camp_blocked,
            "detail": camp_detail,
        }

        dest_ids, missing_groups = self._resolve_destinations_with_errors(route)

        def _build_destination_plan(messages: list[OutboundMessage]) -> dict[str, Any]:
            resolved_entries: list[dict[str, Any]] = []
            for did in dest_ids:
                dcfg = self._destinations.get(did)
                configured = dcfg is not None
                enabled = bool(dcfg.enabled) if dcfg is not None else False
                plugin_name = dcfg.plugin if dcfg is not None else None
                sink_registered = bool(
                    dcfg is not None and self._registry.sinks.get(dcfg.plugin) is not None
                )
                spec = (
                    format_spec_resolver(did)
                    if (configured and format_spec_resolver is not None)
                    else None
                )

                format_checks: list[dict[str, Any]] = []
                warnings: list[str] = []
                errors: list[str] = []
                adaptations: list[str] = []
                format_checks_truncated = len(messages) > _MAX_SIMULATE_PREVIEW_MESSAGES
                fit_eval_truncated = len(messages) > _MAX_SIMULATE_FIT_EVAL
                evaluated_count = 0
                any_fit_failed = False
                if spec is not None and messages:
                    for msg in messages[:_MAX_SIMULATE_FIT_EVAL]:
                        evaluated_count += 1
                        plain_parts = [msg.title]
                        if msg.description:
                            plain_parts.append(render_plain(msg.description))
                        for fld in msg.fields:
                            plain_parts.append(f"{fld.name}: {render_plain(fld.value)}")
                        if msg.url:
                            plain_parts.append(msg.url)
                        if msg.footer:
                            plain_parts.append(f"-- {msg.footer}")
                        plain_text = "\n\n".join(p for p in plain_parts if p)
                        rendered_body = (
                            render_discord(msg.description)
                            if spec.markup == "discord_markdown"
                            else msg.description
                        )
                        eval_msg = msg
                        if spec.markup == "discord_markdown" and msg.fields:
                            eval_msg = msg.model_copy(
                                update={
                                    "fields": [
                                        fld.model_copy(
                                            update={"value": render_discord(fld.value)}
                                        )
                                        for fld in msg.fields
                                    ]
                                }
                            )
                        fc = evaluate_message_against_format(
                            eval_msg,
                            spec,
                            rendered_body=rendered_body,
                            rendered_plain=plain_text,
                        )
                        if not fc.get("ok", True):
                            any_fit_failed = True
                        if len(format_checks) < _MAX_SIMULATE_PREVIEW_MESSAGES:
                            format_checks.append(fc)
                        for w in fc.get("warnings") or []:
                            if len(warnings) < _MAX_SIMULATE_DIAG_WARNINGS and w not in warnings:
                                warnings.append(w)
                        for e in fc.get("errors") or []:
                            if len(errors) < _MAX_SIMULATE_DIAG_WARNINGS and e not in errors:
                                errors.append(e)
                        for a in fc.get("adaptations") or []:
                            if (
                                len(adaptations) < _MAX_SIMULATE_DIAG_WARNINGS
                                and a not in adaptations
                            ):
                                adaptations.append(a)
                    if fit_eval_truncated and len(warnings) < _MAX_SIMULATE_DIAG_WARNINGS:
                        warnings.append(
                            f"Only the first {_MAX_SIMULATE_FIT_EVAL} of {len(messages)} "
                            "messages were checked for format fit"
                        )

                skip_reason: str | None = None
                if not configured:
                    skip_reason = f"Destination '{did}' is not configured"
                elif not enabled:
                    skip_reason = f"Destination '{did}' is disabled"
                elif not sink_registered:
                    skip_reason = f"Sink plugin '{plugin_name}' is not registered"
                elif not messages:
                    skip_reason = "No outbound messages generated"

                would_send = skip_reason is None

                # Match durable outbox enqueue order (`state.py`):
                # 1. Deduplicate identical idempotency_keys first (duplicate is ignored, never
                #    superseding earlier pending rows).
                # 2. Among surviving non-duplicate messages, coalesce `update_or_create` keys
                #    so the LAST (newest) non-duplicate message survives.
                seen_idem_keys: set[str] = set()
                is_dup_idem: list[bool] = []
                last_idx_for_update_key: dict[str, int] = {}
                for idx, msg in enumerate(messages):
                    idem_key = (msg.idempotency_key or "").strip()
                    dup = bool(idem_key and idem_key in seen_idem_keys)
                    if idem_key and not dup:
                        seen_idem_keys.add(idem_key)
                    is_dup_idem.append(dup)
                    if not dup:
                        norm_key = (
                            (msg.update_key or "").strip()
                            if msg.post_mode == "update_or_create"
                            else ""
                        )
                        if norm_key:
                            last_idx_for_update_key[norm_key] = idx

                planned_messages: list[dict[str, Any]] = []
                coalesced_deliveries = 0
                planned_messages_truncated = len(messages) > _MAX_SIMULATE_PREVIEW_MESSAGES
                for idx, msg in enumerate(messages):
                    norm_key = (
                        (msg.update_key or "").strip()
                        if msg.post_mode == "update_or_create"
                        else ""
                    )
                    dup_idem = is_dup_idem[idx]
                    superseded_by_newer = (not dup_idem) and bool(
                        norm_key and last_idx_for_update_key.get(norm_key) != idx
                    )
                    coalesced = dup_idem or superseded_by_newer
                    if would_send and not coalesced:
                        coalesced_deliveries += 1
                    if len(planned_messages) < _MAX_SIMULATE_PREVIEW_MESSAGES:
                        planned_messages.append(
                            {
                                "index": idx,
                                "title": msg.title,
                                "post_mode": msg.post_mode,
                                "update_key": msg.update_key,
                                "coalesced_in_batch": coalesced,
                            }
                        )

                fit_ok: bool | None
                if spec is None or evaluated_count == 0:
                    fit_ok = None
                elif any_fit_failed:
                    fit_ok = False
                elif fit_eval_truncated:
                    fit_ok = None
                else:
                    fit_ok = True
                resolved_entries.append(
                    {
                        "destination_id": did,
                        "plugin": plugin_name,
                        "configured": configured,
                        "enabled": enabled,
                        "sink_registered": sink_registered,
                        "would_send": would_send,
                        "skip_reason": skip_reason,
                        "format_spec": spec.model_dump(mode="json") if spec is not None else None,
                        "fit_ok": fit_ok,
                        "warnings": warnings,
                        "errors": errors,
                        "adaptations": adaptations,
                        "format_checks": format_checks,
                        "format_checks_truncated": format_checks_truncated,
                        "planned_intents": len(messages) if would_send else 0,
                        "coalesced_deliveries": coalesced_deliveries,
                        "coalesced_count": (
                            (len(messages) - coalesced_deliveries) if would_send else 0
                        ),
                        "planned_messages": planned_messages,
                        "planned_messages_truncated": planned_messages_truncated,
                    }
                )

            return {
                "resolved": resolved_entries,
                "missing_groups": missing_groups,
                "total_planned_intents": sum(e["planned_intents"] for e in resolved_entries),
                "total_would_send": sum(e["coalesced_deliveries"] for e in resolved_entries),
            }

        # Match live execute(): short-circuit immediately on disabled campaign BEFORE
        # running custom filters or counting matched events.
        if camp_blocked:
            skipped_checks = [
                {
                    "input_index": idx,
                    "event_id": ev.event_id,
                    "event_type": ev.event_type,
                    "target_id": ev.target_id,
                    "matched": False,
                    "skipped": True,
                    "error": None,
                    "checks": [
                        {
                            "name": "campaign_gate",
                            "passed": False,
                            "skipped": True,
                            "detail": "Skipped filter evaluation because campaign is disabled",
                        }
                    ],
                }
                for idx, ev in enumerate(events)
            ]
            return {
                "status": "skipped",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": False,
                "live_enrichers_ran": False,
                "events_in": events_in,
                "events_matched": 0,
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": campaign_gate["detail"],
                "error": None,
                "campaign_gate": campaign_gate,
                "filter_checks": skipped_checks,
                "enrichment": {"steps": [], "enriched_events": []},
                "formatting": {
                    "formatter": route.formatter,
                    "ok": True,
                    "error": None,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        filter_checks: list[dict[str, Any]] = []
        filtered_pairs: list[tuple[int, InternalEvent]] = []
        first_filter_error: str | None = None
        for idx, ev in enumerate(events):
            diag = self.diagnose_match(
                route,
                ev,
                trigger_mode=trigger_mode,
                apply_filters=apply_filters,
                allowed_targets=allowed_targets,
                camp=camp,
            )
            diag["input_index"] = idx
            filter_checks.append(diag)
            if diag.get("error") and first_filter_error is None:
                first_filter_error = str(diag["error"])
            if diag["matched"]:
                filtered_pairs.append((idx, ev))

        if first_filter_error is not None:
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": False,
                "live_enrichers_ran": False,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": first_filter_error,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {"steps": [], "enriched_events": []},
                "formatting": {
                    "formatter": route.formatter,
                    "ok": True,
                    "error": None,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        if not filtered_pairs:
            return {
                "status": "skipped",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": False,
                "live_enrichers_ran": False,
                "events_in": events_in,
                "events_matched": 0,
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": "No input events matched the route filters",
                "error": None,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {"steps": [], "enriched_events": []},
                "formatting": {
                    "formatter": route.formatter,
                    "ok": True,
                    "error": None,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        # Attach combined multi-source lookup & campaign context for templates
        sources_map: dict[str, Any] = {}
        try:
            for _, ev in filtered_pairs:
                if ev.target_id:
                    sources_map[ev.target_id] = ev.model_dump(mode="json")
        except Exception as exc:
            err_msg = _sanitize_error_text(f"Event serialization failed: {exc}")
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": False,
                "live_enrichers_ran": False,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": err_msg,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {"steps": [], "enriched_events": []},
                "formatting": {
                    "formatter": route.formatter,
                    "ok": False,
                    "error": err_msg,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }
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

        # Stage 2: Enrich sequentially (fault-isolated, deep-copied per step, preview-safe gated)
        enriched: list[InternalEvent] = []
        enrichment_steps: list[dict[str, Any]] = []
        live_enrichers_ran = False
        enricher_deadline = time.perf_counter() + max(1.0, float(total_enricher_budget_seconds))

        for input_idx, event in filtered_pairs:
            try:
                current = event.model_copy(deep=True)
                if sources_map and "sources" not in current.context:
                    current.context["sources"] = copy.deepcopy(sources_map)
                if camp_ctx is not None:
                    current.context["campaign"] = copy.deepcopy(camp_ctx)
            except Exception as exc:
                err_msg = _sanitize_error_text(f"Event copy failed before enrichment: {exc}")
                return {
                    "status": "error",
                    "route_id": route_id,
                    "route_enabled": route.enabled,
                    "trigger_mode": trigger_mode.value,
                    "dry_run": True,
                    "side_effects": live_enrichers_ran,
                    "live_enrichers_ran": live_enrichers_ran,
                    "events_in": events_in,
                    "events_matched": len(filtered_pairs),
                    "messages_out": 0,
                    "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                    "skip_reason": None,
                    "error": err_msg,
                    "campaign_gate": campaign_gate,
                    "filter_checks": filter_checks,
                    "enrichment": {"steps": enrichment_steps, "enriched_events": []},
                    "formatting": {
                        "formatter": route.formatter,
                        "ok": False,
                        "error": err_msg,
                        "count": 0,
                        "previews": [],
                    },
                    "destinations": _build_destination_plan([]),
                }
            for provider_name in route.enrichers:
                provider = self._registry.providers.get(provider_name)
                t0 = time.perf_counter()
                if provider is None:
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": False,
                            "skipped": False,
                            "preview_safe": False,
                            "added_context_keys": [],
                            "duration_ms": 0.0,
                            "error": f"Unknown enricher '{provider_name}'",
                        }
                    )
                    continue

                is_preview_safe = getattr(provider, "preview_safe", False) is True
                if not is_preview_safe and not run_enrichers:
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": True,
                            "skipped": True,
                            "preview_safe": False,
                            "added_context_keys": [],
                            "duration_ms": 0.0,
                            "error": None,
                            "note": (
                                "Skipped in strict side-effect-free mode "
                                "(enable 'Run live enrichers' to invoke)"
                            ),
                        }
                    )
                    continue

                remaining = enricher_deadline - time.perf_counter()
                if remaining <= 0:
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": False,
                            "skipped": True,
                            "preview_safe": is_preview_safe,
                            "added_context_keys": [],
                            "duration_ms": 0.0,
                            "error": "Simulation enrichment time budget exceeded",
                        }
                    )
                    continue

                if not is_preview_safe:
                    live_enrichers_ran = True
                before_keys = set(current.context.keys())
                orig_target_id = current.target_id
                try:
                    # Isolate candidate copy inside error handling so a failing deepcopy
                    # or throwing provider can never abort or partially mutate `current`.
                    candidate = current.model_copy(deep=True)
                    if allowed_targets is not None:
                        candidate.metadata["_strict_target_scope"] = True
                        candidate.metadata["_allowed_targets"] = set(allowed_targets)
                    step_timeout = min(max(0.1, float(enricher_timeout_seconds)), remaining)
                    returned = await asyncio.wait_for(
                        provider.enrich(candidate), timeout=step_timeout
                    )
                    if not isinstance(returned, InternalEvent):
                        raise TypeError(
                            f"Enricher '{provider_name}' returned {type(returned).__name__} "
                            "instead of InternalEvent"
                        )
                    if allowed_targets is not None:
                        returned.metadata.pop("_strict_target_scope", None)
                        returned.metadata.pop("_allowed_targets", None)
                        if (
                            returned.target_id != orig_target_id
                            and (
                                not returned.target_id
                                or returned.target_id not in allowed_targets
                            )
                        ):
                            raise ValueError(
                                f"Enricher '{provider_name}' changed target_id outside "
                                "authorized scope"
                            )
                    current = returned
                    added = sorted(set(current.context.keys()) - before_keys)
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": True,
                            "skipped": False,
                            "preview_safe": is_preview_safe,
                            "added_context_keys": added,
                            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                            "error": None,
                        }
                    )
                except TimeoutError:
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": False,
                            "skipped": False,
                            "preview_safe": is_preview_safe,
                            "added_context_keys": [],
                            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                            "error": f"Enricher '{provider_name}' timed out",
                        }
                    )
                except Exception as exc:
                    enrichment_steps.append(
                        {
                            "event_index": input_idx,
                            "event_id": current.event_id,
                            "enricher": provider_name,
                            "ok": False,
                            "skipped": False,
                            "preview_safe": is_preview_safe,
                            "added_context_keys": [],
                            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                            "error": _sanitize_error_text(str(exc)),
                        }
                    )
            enriched.append(current)

        # Serialize enriched events safely and avoid quadratic `context.sources` blowup
        # for multi-event batches (full `sources` remains attached on `enriched` for formatting).
        enriched_payloads: list[dict[str, Any]] = []
        for idx_pos, ev_obj in enumerate(enriched):
            try:
                dumped = ev_obj.model_dump(mode="json")
            except Exception as exc:
                dumped = {
                    "event_id": ev_obj.event_id,
                    "event_type": ev_obj.event_type,
                    "target_id": ev_obj.target_id,
                    "_serialization_error": _sanitize_error_text(
                        f"Enriched event #{idx_pos + 1} contains non-JSON-serializable context: "
                        f"{exc}"
                    ),
                }
            else:
                if (
                    len(enriched) > 1
                    and isinstance(dumped.get("context"), dict)
                    and "sources" in dumped["context"]
                ):
                    dumped["context"]["sources"] = {
                        "_summarized_in_trace": True,
                        "target_ids": sorted(sources_map.keys()),
                    }
            enriched_payloads.append(dumped)

        # Stage 3: Format
        formatter = self._registry.formatters.get(route.formatter)
        if formatter is None:
            err_msg = f"Unknown formatter '{route.formatter}'"
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": live_enrichers_ran,
                "live_enrichers_ran": live_enrichers_ran,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": err_msg,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {
                    "steps": enrichment_steps,
                    "enriched_events": enriched_payloads,
                },
                "formatting": {
                    "formatter": route.formatter,
                    "ok": False,
                    "error": err_msg,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        try:
            if len(enriched) == 1:
                messages = formatter.format_event(enriched[0])
            else:
                messages = formatter.format_batch(enriched)
        except Exception as exc:
            err_msg = _sanitize_error_text(str(exc))
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": live_enrichers_ran,
                "live_enrichers_ran": live_enrichers_ran,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": err_msg,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {
                    "steps": enrichment_steps,
                    "enriched_events": enriched_payloads,
                },
                "formatting": {
                    "formatter": route.formatter,
                    "ok": False,
                    "error": err_msg,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        # Apply route-level post_mode and bounded collision-resistant update_key defaults
        # identically to execute(), while preserving true total message count before preview cap.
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
            err_msg = _sanitize_error_text(f"Update key normalization failed: {exc}")
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": live_enrichers_ran,
                "live_enrichers_ran": live_enrichers_ran,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": err_msg,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {
                    "steps": enrichment_steps,
                    "enriched_events": enriched_payloads,
                },
                "formatting": {
                    "formatter": route.formatter,
                    "ok": False,
                    "error": err_msg,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        total_messages = len(messages)
        truncated_messages = total_messages > _MAX_SIMULATE_PREVIEW_MESSAGES
        preview_messages = (
            messages[:_MAX_SIMULATE_PREVIEW_MESSAGES] if truncated_messages else messages
        )

        try:
            previews = build_message_previews(preview_messages)
            dest_plan = _build_destination_plan(messages)
        except Exception as exc:
            err_msg = _sanitize_error_text(f"Preview rendering failed: {exc}")
            return {
                "status": "error",
                "route_id": route_id,
                "route_enabled": route.enabled,
                "trigger_mode": trigger_mode.value,
                "dry_run": True,
                "side_effects": live_enrichers_ran,
                "live_enrichers_ran": live_enrichers_ran,
                "events_in": events_in,
                "events_matched": len(filtered_pairs),
                "messages_out": 0,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "skip_reason": None,
                "error": err_msg,
                "campaign_gate": campaign_gate,
                "filter_checks": filter_checks,
                "enrichment": {
                    "steps": enrichment_steps,
                    "enriched_events": enriched_payloads,
                },
                "formatting": {
                    "formatter": route.formatter,
                    "ok": False,
                    "error": err_msg,
                    "count": 0,
                    "previews": [],
                },
                "destinations": _build_destination_plan([]),
            }

        return {
            "status": "dry_run" if total_messages else "skipped",
            "route_id": route_id,
            "route_enabled": route.enabled,
            "trigger_mode": trigger_mode.value,
            "dry_run": True,
            "side_effects": live_enrichers_ran,
            "live_enrichers_ran": live_enrichers_ran,
            "events_in": events_in,
            "events_matched": len(filtered_pairs),
            "messages_out": total_messages,
            "previews_truncated": truncated_messages,
            "previews_limit": _MAX_SIMULATE_PREVIEW_MESSAGES,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "skip_reason": None if total_messages else "Formatter produced 0 messages",
            "error": None,
            "campaign_gate": campaign_gate,
            "filter_checks": filter_checks,
            "enrichment": {
                "steps": enrichment_steps,
                "enriched_events": enriched_payloads,
            },
            "formatting": {
                "formatter": route.formatter,
                "ok": True,
                "error": None,
                "count": total_messages,
                "previews_shown": len(previews),
                "truncated": truncated_messages,
                "previews": previews,
            },
            "destinations": dest_plan,
        }
