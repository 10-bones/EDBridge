"""Tests for the side-effect-free Route Dry-Run & Event Replay Simulator."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import CampaignPermission, Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    DestinationEntryConfig,
    DestinationGroupConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    RouteFilterConfig,
    TargetEntryConfig,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.interfaces import ContextProvider, EventFilter, EventSink, MessageFormatter
from edbridge.core.manifest import DestinationFormatSpec
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.schema import TypeDescriptor
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.templates import ReportTemplate, TemplateFormatter
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins


class _TagFilter(EventFilter):
    name = "score_min"

    def matches(self, event: InternalEvent, config: dict[str, Any] | None = None) -> bool:
        min_score = (config or {}).get("min_score", 0)
        return float(event.data.get("score", 0)) >= float(min_score)


class _OkEnricher(ContextProvider):
    name = "ok_enricher"
    preview_safe = True

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        event.context["enriched_note"] = f"checked:{event.data.get('name', 'unknown')}"
        return event


class _FailingEnricher(ContextProvider):
    name = "failing_enricher"
    preview_safe = True

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        raise RuntimeError(
            "upstream failed at https://user:secret@example.com/webhooks/12345/supersecrettoken?api_key=abc"
        )


class _LiveNetworkEnricher(ContextProvider):
    name = "live_enricher"
    preview_safe = False

    def __init__(self) -> None:
        self.calls = 0

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        self.calls += 1
        event.context["live_lookup"] = f"call-{self.calls}"
        return event


class _PartialMutatingEnricher(ContextProvider):
    name = "partial_mutator"
    preview_safe = True

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        event.context["leaked_partial"] = "must_not_persist"
        raise RuntimeError("Authorization: Bearer super_secret_bearer_token_999 failed")


class _MutatingCustomFilter(EventFilter):
    name = "mutating_filter"

    def __init__(self) -> None:
        self.calls = 0

    def matches(self, event: InternalEvent, config: dict[str, Any] | None = None) -> bool:
        self.calls += 1
        event.data["mutated_by_filter"] = True
        if isinstance(config, dict):
            config["mutated_config"] = True
        return True


class _RaisingCustomFilter(EventFilter):
    name = "raising_filter"

    def matches(self, event: InternalEvent, config: dict[str, Any] | None = None) -> bool:
        _ = (event, config)
        raise RuntimeError("filter crash token=secret_xyz_42")


class _CountingSink(EventSink):
    name = "counting.sink"

    def __init__(self) -> None:
        self.calls: list[OutboundMessage] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        _ = (settings, events)
        self.calls.append(message)
        return DeliveryReceipt(destination_id=destination_id, success=True)


async def test_pipeline_diagnose_match_all_filters(tmp_path: Path) -> None:
    registry = PluginRegistry()
    registry.types.register(
        TypeDescriptor(type_id="game.event", plugin_id="demo", traits=["metric"])
    )
    registry.types.register(
        TypeDescriptor(
            type_id="game.alert",
            plugin_id="demo",
            extends="game.event",
            traits=["metric"],
        )
    )
    registry.register_filter("score_min", _TagFilter())

    targets = TargetRegistry()
    targets.register(Target(target_id="t_prod", plugin="manual", tags=["prod", "priority"]))
    targets.register(Target(target_id="t_dev", plugin="manual", tags=["dev", "secret_tag_xyz"]))
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(registry, targets, {}, state)
        route = RouteEntryConfig(
            targets=["t_prod"],
            filters=RouteFilterConfig(
                event_types=["game.*"],
                has_traits=["metric"],
                extends_type="game.event",
                target_tags=["prod"],
                extra={"min_score": 50},
            ),
            custom_filters=["score_min", "nonexistent_filter"],
            formatter="tpl_a",
        )

        good_ev = InternalEvent(
            event_type="game.alert",
            source_id="src",
            target_id="t_prod",
            data={"score": 75},
            traits={"metric": {"value": 75}},
        )
        diag_ok = pipe.diagnose_match(route, good_ev)
        assert diag_ok["matched"] is True
        assert all(c["passed"] for c in diag_ok["checks"])

        bad_ev = InternalEvent(
            event_type="other.ping",
            source_id="src",
            target_id="t_dev",
            data={"score": 10},
            traits={},
            metadata={"auto_post": False},
        )
        diag_fail = pipe.diagnose_match(route, bad_ev, trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert diag_fail["matched"] is False
        by_name = {c["name"]: c for c in diag_fail["checks"]}
        assert by_name["targets"]["passed"] is False
        assert by_name["event_types"]["passed"] is False
        assert by_name["has_traits"]["passed"] is False
        assert by_name["extends_type"]["passed"] is False
        assert by_name["target_tags"]["passed"] is False
        # Custom filters short-circuit when earlier rules fail (matching live matches_event())
        assert by_name["custom_filter:score_min"]["passed"] is False
        assert by_name["custom_filter:score_min"].get("skipped") is True
        assert by_name["custom_filter:nonexistent_filter"]["passed"] is False
        assert by_name["custom_filter:nonexistent_filter"].get("skipped") is True
        assert by_name["client_options"]["passed"] is False

        # When earlier rules pass, score_min runs and rejects, short-circuiting subsequent filters
        low_score_ev = InternalEvent(
            event_type="game.alert",
            source_id="src",
            target_id="t_prod",
            data={"score": 10},
            traits={"metric": {"value": 10}},
        )
        diag_custom = pipe.diagnose_match(route, low_score_ev)
        custom_map = {c["name"]: c for c in diag_custom["checks"]}
        assert custom_map["custom_filter:score_min"]["passed"] is False
        assert not custom_map["custom_filter:score_min"].get("skipped")
        assert custom_map["custom_filter:nonexistent_filter"].get("skipped") is True

        # allowed_targets hides existence/tags of inaccessible targets
        diag_hidden = pipe.diagnose_match(route, bad_ev, allowed_targets={"t_prod"})
        hidden_tags = next(c for c in diag_hidden["checks"] if c["name"] == "target_tags")
        assert hidden_tags["passed"] is False
        assert "secret_tag_xyz" not in hidden_tags["detail"]
        assert "not accessible" in hidden_tags["detail"].lower()

        # Manual trigger + apply_filters=False bypasses filters/auto_post ONLY within target scope
        diag_out_of_scope = pipe.diagnose_match(
            route, bad_ev, trigger_mode=TriggerMode.MANUAL, apply_filters=False
        )
        assert diag_out_of_scope["matched"] is False
        assert any(
            c["name"] == "target_scope" and c["passed"] is False
            for c in diag_out_of_scope["checks"]
        )
        in_scope_bad_ev = bad_ev.model_copy(update={"target_id": "t_prod"})
        diag_manual = pipe.diagnose_match(
            route, in_scope_bad_ev, trigger_mode=TriggerMode.MANUAL, apply_filters=False
        )
        assert diag_manual["matched"] is True
    finally:
        await state.close()


async def test_pipeline_simulate_full_trace_and_zero_side_effects(tmp_path: Path) -> None:
    registry = PluginRegistry()
    registry.register_provider("ok_enricher", _OkEnricher())
    registry.register_provider("failing_enricher", _FailingEnricher())
    sink = _CountingSink()
    registry.register_sink("counting.sink", sink)

    tpl = ReportTemplate(
        template_id="ops_card",
        title="Status: {{data.name}} ({{campaign.name}})",
        body="Note: **{{context.enriched_note}}** — " + ("x" * 160),
    )
    registry.register_formatter("ops_card", TemplateFormatter(tpl))

    targets = TargetRegistry()
    targets.register(Target(target_id="t1", plugin="manual"))
    destinations = {
        "d_active": DestinationEntryConfig(plugin="counting.sink", enabled=True),
        "d_disabled": DestinationEntryConfig(plugin="counting.sink", enabled=False),
        "d_sms": DestinationEntryConfig(plugin="counting.sink", enabled=True),
    }
    groups = {
        "g_bundle": DestinationGroupConfig(name="Bundle", destinations=["d_sms"]),
    }
    campaigns = {
        "camp_ops": CampaignConfig(name="Ops Center", enabled=True, targets=["t1"], routes=["r1"]),
    }
    callbacks: list[Any] = []

    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(
            registry,
            targets,
            destinations,
            state,
            destination_groups=groups,
            campaigns=campaigns,
            on_execution_finished=lambda res: callbacks.append(res),
        )
        route = RouteEntryConfig(
            targets=["t1"],
            enrichers=["ok_enricher", "failing_enricher", "missing_enricher"],
            formatter="ops_card",
            destinations=["d_active", "d_disabled"],
            destination_groups=["g_bundle", "g_missing"],
            campaign_id="camp_ops",
            post_mode="update_or_create",
            update_key="{route_id}:{target_id}:{name}",
        )
        ev = InternalEvent(
            event_type="ops.status",
            source_id="src",
            target_id="t1",
            data={"name": "Alpha"},
        )

        def _spec_resolver(did: str) -> DestinationFormatSpec | None:
            if did == "d_sms":
                return DestinationFormatSpec(
                    sink_type="sms.twilio",
                    label="SMS",
                    markup="plain",
                    max_body_chars=80,
                    max_total_chars=100,
                    max_fields=0,
                )
            return DestinationFormatSpec(
                sink_type="discord.webhook",
                label="Discord",
                markup="discord_markdown",
                max_title_chars=256,
                max_body_chars=4096,
            )

        trace = await pipe.simulate(
            "r1",
            route,
            [ev],
            trigger_mode=TriggerMode.EVENT_DRIVEN,
            format_spec_resolver=_spec_resolver,
        )

        assert trace["status"] == "dry_run"
        assert trace["dry_run"] is True
        assert trace["side_effects"] is False
        assert trace["events_in"] == 1
        assert trace["events_matched"] == 1
        assert trace["messages_out"] == 1
        assert trace["campaign_gate"]["passed"] is True

        # Enrichment trace: ok + fault-isolated sanitized error + unknown enricher
        steps = {s["enricher"]: s for s in trace["enrichment"]["steps"]}
        assert steps["ok_enricher"]["ok"] is True
        assert steps["ok_enricher"]["added_context_keys"] == ["enriched_note"]
        assert steps["failing_enricher"]["ok"] is False
        assert "supersecrettoken" not in (steps["failing_enricher"]["error"] or "")
        assert "user:secret" not in (steps["failing_enricher"]["error"] or "")
        assert "api_key=abc" not in (steps["failing_enricher"]["error"] or "")
        assert "<redacted>" in (steps["failing_enricher"]["error"] or "")
        assert steps["missing_enricher"]["ok"] is False

        # Formatting trace with rendered template, post_mode, and update_key
        assert trace["formatting"]["ok"] is True
        assert trace["formatting"]["count"] == 1
        prev = trace["formatting"]["previews"][0]
        assert prev["message"]["title"] == "Status: Alpha (Ops Center)"
        assert "checked:Alpha" in prev["plain"]
        assert prev["message"]["post_mode"] == "update_or_create"
        assert prev["message"]["update_key"] == "r1:t1:Alpha"

        # Destination delivery plan + missing group + format compatibility
        assert trace["destinations"]["missing_groups"] == ["g_missing"]
        assert trace["destinations"]["total_would_send"] == 2
        dest_map = {d["destination_id"]: d for d in trace["destinations"]["resolved"]}
        assert dest_map["d_active"]["would_send"] is True
        assert dest_map["d_active"]["fit_ok"] is True
        assert dest_map["d_disabled"]["would_send"] is False
        assert "disabled" in (dest_map["d_disabled"]["skip_reason"] or "").lower()
        assert dest_map["d_sms"]["would_send"] is True
        assert dest_map["d_sms"]["fit_ok"] is False
        assert len(dest_map["d_sms"]["errors"]) >= 1

        # Strict side-effect-free assertions
        assert sink.calls == []
        assert callbacks == []
        assert await state.list_delivery_outbox() == []
        # Input event must not be mutated
        assert "enriched_note" not in ev.context
        assert "campaign" not in ev.context
    finally:
        await state.close()


async def test_pipeline_simulate_disabled_campaign_and_filter_skip(tmp_path: Path) -> None:
    registry = PluginRegistry()
    registry.register_formatter(
        "simple",
        TemplateFormatter(ReportTemplate(template_id="simple", title="Hello", body="World")),
    )
    targets = TargetRegistry()
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(
            registry,
            targets,
            {},
            state,
            campaigns={"c_off": CampaignConfig(name="Paused Camp", enabled=False, routes=["r1"])},
        )
        route = RouteEntryConfig(
            formatter="simple",
            campaign_id="c_off",
            filters=RouteFilterConfig(event_types=["wanted.*"]),
        )
        ev = InternalEvent(event_type="wanted.event", source_id="src")

        blocked = await pipe.simulate("r1", route, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert blocked["status"] == "skipped"
        assert blocked["campaign_gate"]["passed"] is False
        assert blocked["messages_out"] == 0

        manual = await pipe.simulate("r1", route, [ev], trigger_mode=TriggerMode.MANUAL)
        assert manual["status"] == "dry_run"
        assert manual["campaign_gate"]["passed"] is True
        assert manual["messages_out"] == 1

        wrong_ev = InternalEvent(event_type="other.event", source_id="src")
        skipped = await pipe.simulate("r1", route, [wrong_ev], trigger_mode=TriggerMode.MANUAL)
        assert skipped["status"] == "skipped"
        assert skipped["events_matched"] == 0
        assert skipped["filter_checks"][0]["matched"] is False
    finally:
        await state.close()


async def test_pipeline_simulate_preview_safe_and_live_enricher_opt_in(tmp_path: Path) -> None:
    registry = PluginRegistry()
    live_enr = _LiveNetworkEnricher()
    registry.register_provider("ok_enricher", _OkEnricher())
    registry.register_provider("live_enricher", live_enr)
    registry.register_formatter(
        "simple",
        TemplateFormatter(
            ReportTemplate(
                template_id="simple",
                title="Note {{context.enriched_note}}",
                body="Live={{context.live_lookup}}",
            )
        ),
    )
    targets = TargetRegistry()
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(registry, targets, {}, state)
        route = RouteEntryConfig(
            enrichers=["ok_enricher", "live_enricher"],
            formatter="simple",
        )
        ev = InternalEvent(event_type="ops.ping", source_id="src", data={"name": "Beta"})

        # Strict dry-run (default run_enrichers=False): preview_safe runs, live skipped
        strict = await pipe.simulate("r1", route, [ev])
        assert strict["side_effects"] is False
        assert strict["live_enrichers_ran"] is False
        assert live_enr.calls == 0
        steps = {s["enricher"]: s for s in strict["enrichment"]["steps"]}
        assert steps["ok_enricher"]["ok"] is True
        assert steps["live_enricher"]["skipped"] is True

        # Explicit opt-in (run_enrichers=True): live enricher executes and flags side_effects
        opted = await pipe.simulate("r1", route, [ev], run_enrichers=True)
        assert opted["side_effects"] is True
        assert opted["live_enrichers_ran"] is True
        assert live_enr.calls == 1
        assert "call-1" in opted["formatting"]["previews"][0]["plain"]
    finally:
        await state.close()


async def test_pipeline_enricher_partial_mutation_rollback_and_secret_scrubbing(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    registry.register_provider("partial_mutator", _PartialMutatingEnricher())
    sink = _CountingSink()
    registry.register_sink("counting.sink", sink)
    registry.register_formatter(
        "simple",
        TemplateFormatter(
            ReportTemplate(
                template_id="simple",
                title="T",
                body="Leaked={{context.leaked_partial}}",
            )
        ),
    )
    targets = TargetRegistry()
    destinations = {"d1": DestinationEntryConfig(plugin="counting.sink", enabled=True)}
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(registry, targets, destinations, state)
        route = RouteEntryConfig(
            enrichers=["partial_mutator"],
            formatter="simple",
            destinations=["d1"],
        )
        ev = InternalEvent(event_type="ops.ping", source_id="src")

        # 1. simulate() must roll back partial mutations and redact Bearer secret
        sim = await pipe.simulate("r1", route, [ev])
        step = sim["enrichment"]["steps"][0]
        assert step["ok"] is False
        assert "super_secret_bearer_token_999" not in (step["error"] or "")
        assert "<redacted>" in (step["error"] or "")
        assert "leaked_partial" not in sim["enrichment"]["enriched_events"][0]["context"]
        assert "must_not_persist" not in sim["formatting"]["previews"][0]["plain"]

        # 2. execute() must also roll back partial mutations on enricher failure
        res = await pipe.execute("r1", route, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert res.status == "ok"
        assert len(sink.calls) == 1
        assert "must_not_persist" not in sink.calls[0].description
    finally:
        await state.close()


async def test_pipeline_custom_filter_isolation_disabled_campaign_and_error(
    tmp_path: Path,
) -> None:
    registry = PluginRegistry()
    mut_filter = _MutatingCustomFilter()
    registry.register_filter("mutating_filter", mut_filter)
    registry.register_filter("raising_filter", _RaisingCustomFilter())
    registry.register_formatter(
        "simple",
        TemplateFormatter(ReportTemplate(template_id="simple", title="Hello", body="World")),
    )
    targets = TargetRegistry()
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(
            registry,
            targets,
            {},
            state,
            campaigns={"c_off": CampaignConfig(name="Paused", enabled=False, routes=["r1"])},
        )
        extra_cfg = {"threshold": 5}
        route_paused = RouteEntryConfig(
            formatter="simple",
            campaign_id="c_off",
            filters=RouteFilterConfig(extra=extra_cfg),
            custom_filters=["mutating_filter"],
        )
        ev = InternalEvent(event_type="wanted.event", source_id="src", data={"x": 1})

        # Disabled campaign short-circuits BEFORE invoking filters
        blocked = await pipe.simulate(
            "r1", route_paused, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN
        )
        assert blocked["status"] == "skipped"
        assert blocked["events_matched"] == 0
        assert blocked["filter_checks"][0]["matched"] is False
        assert mut_filter.calls == 0

        # Active simulation invokes custom filter on deep copy (no mutation of caller event/route)
        route_active = RouteEntryConfig(
            formatter="simple",
            filters=RouteFilterConfig(extra={"threshold": 5}),
            custom_filters=["mutating_filter"],
        )
        ok_res = await pipe.simulate("r2", route_active, [ev])
        assert ok_res["status"] == "dry_run"
        assert mut_filter.calls == 1
        assert "mutated_by_filter" not in ev.data
        assert "mutated_config" not in route_active.filters.extra

        # Raising custom filter yields status="error" and scrubs secret
        route_err = RouteEntryConfig(
            formatter="simple",
            custom_filters=["raising_filter"],
        )
        err_res = await pipe.simulate("r3", route_err, [ev])
        assert err_res["status"] == "error"
        assert "secret_xyz_42" not in (err_res["error"] or "")
        assert "<redacted>" in (err_res["error"] or "")
    finally:
        await state.close()


async def test_pipeline_simulate_coalescing_and_fit_ok_none(tmp_path: Path) -> None:
    class _PerEventFormatter(MessageFormatter):
        name = "per_event"

        def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
            return [
                OutboundMessage(
                    title=f"Card {event.data.get('seq')}",
                    description="Body",
                    source_event_ids=[event.event_id],
                )
            ]

    registry = PluginRegistry()
    registry.register_sink("counting.sink", _CountingSink())
    registry.register_formatter("per_event", _PerEventFormatter())
    targets = TargetRegistry()
    destinations = {"d1": DestinationEntryConfig(plugin="counting.sink", enabled=True)}
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(registry, targets, destinations, state)
        route = RouteEntryConfig(
            formatter="per_event",
            destinations=["d1"],
            post_mode="update_or_create",
            update_key="{route_id}:{target_id}",
        )
        ev1 = InternalEvent(event_type="ops.ping", source_id="src", target_id="t1", data={"seq": 1})
        ev2 = InternalEvent(event_type="ops.ping", source_id="src", target_id="t1", data={"seq": 2})

        trace = await pipe.simulate("r1", route, [ev1, ev2])
        assert trace["messages_out"] == 2
        assert trace["destinations"]["total_planned_intents"] == 2
        assert trace["destinations"]["total_would_send"] == 1
        d1 = trace["destinations"]["resolved"][0]
        assert d1["fit_ok"] is None
        assert d1["planned_intents"] == 2
        assert d1["coalesced_deliveries"] == 1
        assert d1["coalesced_count"] == 1
        # Live outbox keeps the NEWEST (last) update; earlier superseded intent is coalesced
        assert d1["planned_messages"][0]["coalesced_in_batch"] is True
        assert d1["planned_messages"][1]["coalesced_in_batch"] is False
    finally:
        await state.close()


def test_markup_link_placeholder_no_attribute_breakout() -> None:
    from edbridge.core.markup import render_html

    rendered = render_html("[click](https://example.com/||spoiler||)")
    assert '<a href="https://example.com/||spoiler||"' in rendered
    assert 'target="_blank"' in rendered
    assert 'rel="noopener noreferrer"' in rendered
    assert "<span" not in rendered

    # Nested subtext links must also harden attributes and never expand placeholders in href
    subtext = render_html("-# [sub](https://example.com/||spoiler||) and ||real||")
    assert '<div class="edb-subtext">' in subtext
    assert (
        '<a href="https://example.com/||spoiler||" target="_blank" rel="noopener noreferrer">'
        in subtext
    )
    assert '<span class="edb-spoiler">real</span>' in subtext


async def test_ed_session_enricher_strict_target_no_fallback() -> None:
    from edbridge_elite.pack.server.plugins.elite_dangerous.session import (
        EdSessionEnricher,
        SessionStateTracker,
    )

    tracker = SessionStateTracker()
    tracker.update_from_journal("t_secret", {"event": "Commander", "Name": "Alice", "FID": "F1"})
    enricher = EdSessionEnricher(tracker)

    # Explicit mismatched target_id must never fall back to another target's session
    ev_other = InternalEvent(
        event_type="demo.ping",
        source_id="src",
        target_id="t_other",
        traits={"actor": {"name": "Alice"}},
    )
    out_other = await enricher.enrich(ev_other)
    assert "ed_session" not in out_other.context

    # Scoped preview with missing target_id must never fall back to commander or sole session
    ev_scoped = InternalEvent(
        event_type="demo.ping",
        source_id="src",
        target_id=None,
        traits={"actor": {"name": "Alice"}},
        metadata={"_strict_target_scope": True},
    )
    out_scoped = await enricher.enrich(ev_scoped)
    assert "ed_session" not in out_scoped.context


async def test_live_formatter_error_sanitizes_structured_secrets(tmp_path: Path) -> None:
    class _SecretCrashFormatter(MessageFormatter):
        name = "secret_crash"

        def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
            _ = event
            raise RuntimeError(
                'upstream error {"api_key": "sk-proj-secret1234567890abcdef", '
                '"token": "ghp_1234567890abcdef123456"}'
            )

    registry = PluginRegistry()
    registry.register_formatter("secret_crash", _SecretCrashFormatter())
    targets = TargetRegistry()
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        pipe = Pipeline(registry, targets, {}, state)
        route = RouteEntryConfig(formatter="secret_crash")
        ev = InternalEvent(event_type="ops.ping", source_id="src")
        res = await pipe.execute("r1", route, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert res.status == "error"
        assert "sk-proj-secret1234567890abcdef" not in (res.error or "")
        assert "ghp_1234567890abcdef123456" not in (res.error or "")
        assert "<redacted>" in (res.error or "")
    finally:
        await state.close()


async def test_http_simulate_route_saved_draft_validation_and_rbac(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
        plugins={"webhook": PluginEntryConfig(enabled=True)},
        targets={
            "t1": TargetEntryConfig(plugin="manual"),
            "t2": TargetEntryConfig(plugin="manual"),
            "t3": TargetEntryConfig(plugin="manual"),
        },
        destinations={
            "d1": DestinationEntryConfig(
                plugin="webhook.generic", settings={"url": "https://example.invalid/hook1"}
            ),
            "d2": DestinationEntryConfig(
                plugin="webhook.generic", settings={"url": "https://example.invalid/hook2"}
            ),
            "d3": DestinationEntryConfig(
                plugin="webhook.generic", settings={"url": "https://example.invalid/hook3"}
            ),
        },
        destination_groups={
            "g_secret": DestinationGroupConfig(name="Secret", destinations=["d2"]),
            "g_mixed": DestinationGroupConfig(name="Mixed", destinations=["d1", "d2"]),
            "g_unowned": DestinationGroupConfig(name="Unowned", destinations=["d1"]),
            "g_ok": DestinationGroupConfig(name="Allowed", destinations=["d1"]),
        },
        campaigns={
            "c1": CampaignConfig(
                name="Alpha",
                targets=["t1", "t2"],
                destinations=["d1", "d2"],
                destination_groups=["g_mixed", "g_ok"],
                templates=["tpl_1"],
                enrichers=["ok_enricher", "live_enricher"],
                routes=["r_plain", "r_enriched", "r_live", "r_shared"],
            ),
            "c2": CampaignConfig(
                name="Beta",
                targets=["t3"],
                destinations=["d3"],
                templates=["tpl_c2"],
                variables={"secret_key": "BETA_TOP_SECRET"},
                routes=["r_shared", "r_big_c2"],
            ),
            "c3": CampaignConfig(
                name="GammaNoEnrichers",
                targets=["t1"],
                destinations=["d1"],
                templates=["tpl_1"],
                enrichers=[],
                routes=["r_no_enr"],
            ),
        },
        templates={
            "tpl_1": {
                "template_id": "tpl_1",
                "campaign_id": "c1",
                "title": "Event: {{data.msg}}",
                "body": "From {{target_id}}",
            },
            "tpl_c2": {
                "template_id": "tpl_c2",
                "campaign_id": "c2",
                "title": "Secret {{campaign.variables.secret_key}}",
                "body": "Private Beta Template",
            },
        },
        routes={
            "r_plain": RouteEntryConfig(
                targets=["t1"],
                filters=RouteFilterConfig(event_types=["demo.*"]),
                formatter="tpl_1",
                destinations=["d1"],
                campaign_id="c1",
            ),
            "r_enriched": RouteEntryConfig(
                targets=["t1"],
                enrichers=["ok_enricher"],
                formatter="tpl_1",
                destinations=["d1"],
                campaign_id="c1",
            ),
            "r_live": RouteEntryConfig(
                targets=["t1"],
                enrichers=["live_enricher"],
                formatter="tpl_1",
                destinations=["d1"],
                campaign_id="c1",
            ),
            "r_shared": RouteEntryConfig(
                targets=["t1"],
                formatter="tpl_c2",
                destinations=["d1"],
                campaign_id="c2",
            ),
            "r_big_c2": RouteEntryConfig(
                targets=["t3"],
                enrichers=[f"e_{i}" for i in range(20)],
                formatter="tpl_c2",
                destinations=["d3"],
                campaign_id="c2",
            ),
            "r_no_enr": RouteEntryConfig(
                targets=["t1"],
                enrichers=["live_enricher"],
                formatter="tpl_1",
                destinations=["d1"],
                campaign_id="c3",
            ),
        },
    )

    import yaml

    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    bridge = BridgeApp(cfg, plugins=get_builtin_plugins(), config_path=cfg_path)
    live_enr = _LiveNetworkEnricher()
    bridge.registry.register_provider("ok_enricher", _OkEnricher())
    bridge.registry.register_provider("live_enricher", live_enr)
    bridge.registry.register_provider("disallowed_enricher", _LiveNetworkEnricher())
    await bridge.startup(start_sources=False)
    # Populate instance format cache for both allowed (d1) and inaccessible (d2) destinations
    bridge._instance_destination_formats["d1"] = DestinationFormatSpec(
        sink_type="webhook.generic", label="D1", markup="plain"
    )
    bridge._instance_destination_formats["d2"] = DestinationFormatSpec(
        sink_type="webhook.generic", label="D2", markup="plain"
    )
    # Register a built-in plugin formatter name to verify template collision protection
    bridge._plugin_formatter_names.add("builtin.reserved")
    bridge.registry.register_formatter(
        "builtin.reserved",
        TemplateFormatter(ReportTemplate(template_id="builtin.reserved", title="P", body="B")),
    )

    admin_user = await bridge.auth.create_user("admin", "AdminPass123!", role=Role.ADMIN)
    viewer_user = await bridge.auth.create_user("viewer", "ViewerPass123!", role=Role.MEMBER)
    await bridge.auth.set_campaign_membership(
        viewer_user.user_id,
        "c1",
        permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
        allowed_targets=["t1"],
        allowed_destinations=["d1"],
    )
    operator_user = await bridge.auth.create_user(
        "operator", "OperatorPass123!", role=Role.COMMANDER
    )
    await bridge.auth.set_campaign_membership(
        operator_user.user_id,
        "c1",
        permissions=[
            CampaignPermission.CAMPAIGN_VIEW.value,
            CampaignPermission.ROUTE_MANAGE.value,
        ],
        allowed_targets=["t1"],
        allowed_destinations=["d1"],
    )
    # Give operator view-only access to c2 to verify cross-campaign resource mixing is blocked
    await bridge.auth.set_campaign_membership(
        operator_user.user_id,
        "c2",
        permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
        allowed_targets=["t3"],
        allowed_destinations=["d3"],
    )
    enricher_user = await bridge.auth.create_user(
        "enricher", "EnricherPass123!", role=Role.COMMANDER
    )
    await bridge.auth.set_campaign_membership(
        enricher_user.user_id,
        "c1",
        permissions=[
            CampaignPermission.CAMPAIGN_VIEW.value,
            CampaignPermission.ROUTE_MANAGE.value,
            CampaignPermission.DATA_POLL.value,
            CampaignPermission.CARD_CREATE.value,
        ],
        allowed_targets=["t1"],
        allowed_destinations=["d1"],
    )
    await bridge.auth.set_campaign_membership(
        enricher_user.user_id,
        "c2",
        permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
        allowed_targets=["t3"],
        allowed_destinations=["d3"],
    )
    await bridge.auth.set_campaign_membership(
        enricher_user.user_id,
        "c3",
        permissions=[
            CampaignPermission.CAMPAIGN_VIEW.value,
            CampaignPermission.DATA_POLL.value,
        ],
        allowed_targets=["t1"],
        allowed_destinations=["d1"],
    )
    admin_tok = await bridge.auth.create_session(admin_user.user_id)
    viewer_tok = await bridge.auth.create_session(viewer_user.user_id)
    operator_tok = await bridge.auth.create_session(operator_user.user_id)
    enricher_tok = await bridge.auth.create_session(enricher_user.user_id)

    web_app = create_web_app(bridge, api_token="", ui_enabled=False)
    sample_event = {
        "event_type": "demo.ping",
        "source_id": "test",
        "target_id": "t1",
        "data": {"msg": "Hello Simulator"},
    }

    try:
        async with TestClient(TestServer(web_app)) as client:
            admin_h = {"Cookie": f"edbridge_session={admin_tok}"}
            viewer_h = {"Cookie": f"edbridge_session={viewer_tok}"}
            operator_h = {"Cookie": f"edbridge_session={operator_tok}"}
            enricher_h = {"Cookie": f"edbridge_session={enricher_tok}"}

            # 0. Unauthenticated request rejected with 401
            r_unauth = await client.post(
                "/api/v1/routes/simulate",
                json={"route_id": "r_plain", "events": [sample_event]},
            )
            assert r_unauth.status == 401

            # 1. Admin simulates saved route
            r = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={"route_id": "r_plain", "events": [sample_event]},
            )
            assert r.status == 200
            data = await r.json()
            assert data["status"] == "dry_run"
            assert data["dry_run"] is True
            assert data["messages_out"] == 1
            assert data["formatting"]["previews"][0]["message"]["title"] == "Event: Hello Simulator"

            # 2. Admin simulates unsaved draft route (strips UI-only keys cleanly)
            r = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={
                    "route_id": "unsaved_draft",
                    "route": {
                        "route_id": "unsaved_draft",
                        "paused": False,
                        "timer_id": "t_0",
                        "mode": "event_driven",
                        "formatter": "tpl_1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                        "update_key": "k:{target_id}",
                        "post_mode": "update_or_create",
                    },
                    "events": [sample_event],
                },
            )
            assert r.status == 200
            draft_data = await r.json()
            assert draft_data["status"] == "dry_run"
            assert draft_data["formatting"]["previews"][0]["message"]["update_key"] == "k:t1"

            # 3. Validation checks
            r_empty = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={"route_id": "r_plain", "events": []},
            )
            assert r_empty.status == 400

            r_too_many = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={"route_id": "r_plain", "events": [sample_event] * 51},
            )
            assert r_too_many.status == 400

            r_bad_mode = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={
                    "route_id": "r_plain",
                    "events": [sample_event],
                    "trigger_mode": "invalid_mode",
                },
            )
            assert r_bad_mode.status == 400

            r_unknown = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={"route_id": "does_not_exist", "events": [sample_event]},
            )
            assert r_unknown.status == 404

            # 4. Non-admin RBAC checks
            # Viewer can simulate saved route without enrichers when targets/dests are allowed
            r_v_ok = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "r_plain", "events": [sample_event]},
            )
            assert r_v_ok.status == 200

            # Viewer cannot simulate saved route that runs live enrichers
            r_v_enrich = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={
                    "route_id": "r_live",
                    "events": [sample_event],
                    "run_enrichers": True,
                },
            )
            assert r_v_enrich.status == 403
            assert live_enr.calls == 0

            # Viewer CAN simulate r_live in strict dry-run (live enricher skipped, no side effects)
            r_v_live_strict = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "r_live", "events": [sample_event]},
            )
            assert r_v_live_strict.status == 200
            v_strict_data = await r_v_live_strict.json()
            assert v_strict_data["side_effects"] is False
            assert live_enr.calls == 0

            # Viewer gets uniform 403 (not 404) for nonexistent saved route (no existence oracle)
            r_v_unknown = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "does_not_exist", "events": [sample_event]},
            )
            assert r_v_unknown.status == 403

            # Viewer cannot leak c2.variables via shared route owned by c2
            r_v_shared = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "r_shared", "events": [sample_event]},
            )
            assert r_v_shared.status == 403

            # Viewer cannot submit an unauthorized event.target_id (t2)
            r_v_bad_ev_target = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={
                    "route_id": "r_plain",
                    "events": [{**sample_event, "target_id": "t2"}],
                },
            )
            assert r_v_bad_ev_target.status == 403

            # /api/v1/schemas hides private templates, instance formats, and mixed/unowned groups
            r_schemas_v = await client.get("/api/v1/schemas", headers=viewer_h)
            assert r_schemas_v.status == 200
            schemas_v = await r_schemas_v.json()
            assert "tpl_1" in schemas_v["formatters"]
            assert "tpl_c2" not in schemas_v["formatters"]
            assert "d1" in schemas_v["destination_instance_formats"]
            assert "d2" not in schemas_v["destination_instance_formats"]
            assert "d3" not in schemas_v["destination_instance_formats"]
            assert "g_ok" in schemas_v["destination_groups"]
            assert "g_mixed" not in schemas_v["destination_groups"]
            assert "g_unowned" not in schemas_v["destination_groups"]
            assert "g_secret" not in schemas_v["destination_groups"]

            # /api/v1/resources applies the same destination group filtering
            r_res_v = await client.get("/api/v1/resources", headers=viewer_h)
            assert r_res_v.status == 200
            res_v = await r_res_v.json()
            assert "g_ok" in res_v["destination_groups"]
            assert "g_mixed" not in res_v["destination_groups"]
            assert "g_unowned" not in res_v["destination_groups"]

            # Oversized inaccessible saved route returns uniform 403 (not 400 oracle)
            r_v_big = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "r_big_c2", "events": [sample_event]},
            )
            assert r_v_big.status == 403

            # Strict boolean checks reject string "false" for run_enrichers and dry_run
            r_str_bool = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={"route_id": "r_live", "events": [sample_event], "run_enrichers": "false"},
            )
            assert r_str_bool.status == 400
            r_trig_str_bool = await client.post(
                "/api/v1/routes/r_live/trigger",
                headers=admin_h,
                json={"dry_run": "false"},
            )
            assert r_trig_str_bool.status == 400

            # Viewer cannot use alternate trigger endpoints with dry_run=True to run live enrichers
            r_v_trig_route = await client.post(
                "/api/v1/routes/r_live/trigger",
                headers=viewer_h,
                json={"dry_run": True},
            )
            assert r_v_trig_route.status == 403
            r_v_trig_camp = await client.post(
                "/api/v1/campaigns/c1/trigger",
                headers=viewer_h,
                json={"dry_run": True},
            )
            assert r_v_trig_camp.status == 403
            assert live_enr.calls == 0

            # Viewer cannot simulate draft route without ROUTE_MANAGE
            r_v_draft = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_v_draft.status == 403

            # Operator with ROUTE_MANAGE can simulate draft in c1 using allowed resources
            r_op_ok = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_op_ok.status == 200

            # Operator blocked from draft referencing inaccessible target t2
            r_op_bad_t = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t2"],
                        "destinations": ["d1"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_op_bad_t.status == 403

            # Operator blocked from draft referencing inaccessible dest d2 via group (no ID leak)
            r_op_bad_d = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destination_groups": ["g_secret"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_op_bad_d.status == 403
            assert "d2" not in (await r_op_bad_d.text())

            # Operator blocked from unknown destination group with uniform 403
            r_op_unknown_grp = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destination_groups": ["g_does_not_exist"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_op_unknown_grp.status == 403

            # Operator blocked from cross-campaign mixing (c1 route + c2 target/dest/tpl)
            for bad_draft in [
                {
                    "formatter": "tpl_1",
                    "campaign_id": "c1",
                    "targets": ["t3"],
                    "destinations": ["d1"],
                },
                {
                    "formatter": "tpl_1",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "destinations": ["d3"],
                },
                {
                    "formatter": "tpl_c2",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "destinations": ["d1"],
                },
            ]:
                r_mix = await client.post(
                    "/api/v1/routes/simulate",
                    headers=operator_h,
                    json={"route_id": "r_plain", "route": bad_draft, "events": [sample_event]},
                )
                assert r_mix.status == 403

            # Operator (ROUTE_MANAGE only, no DATA_POLL/CARD_*) cannot run live enrichers
            r_op_live = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={"route_id": "r_live", "events": [sample_event], "run_enrichers": True},
            )
            assert r_op_live.status == 403
            assert live_enr.calls == 0

            # Enricher user (has DATA_POLL + c1.enrichers allowlist) CAN run live_enricher
            r_enr_ok = await client.post(
                "/api/v1/routes/simulate",
                headers=enricher_h,
                json={"route_id": "r_live", "events": [sample_event], "run_enrichers": True},
            )
            assert r_enr_ok.status == 200
            enr_ok_data = await r_enr_ok.json()
            assert enr_ok_data["side_effects"] is True
            assert enr_ok_data["live_enrichers_ran"] is True
            assert live_enr.calls == 1

            # Enricher user blocked from enricher NOT in campaign allowlist
            r_enr_blocked = await client.post(
                "/api/v1/routes/simulate",
                headers=enricher_h,
                json={
                    "route_id": "r_live",
                    "route": {
                        "formatter": "tpl_1",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                        "enrichers": ["disallowed_enricher"],
                    },
                    "events": [sample_event],
                    "run_enrichers": True,
                },
            )
            assert r_enr_blocked.status == 403

            # /api/v1/events/enrich blocks bad target_id, cross-campaign mix, and empty allowlist
            r_ev_enrich_bad_t = await client.post(
                "/api/v1/events/enrich",
                headers=enricher_h,
                json={
                    "event": {**sample_event, "target_id": "t2"},
                    "enrichers": ["ok_enricher"],
                },
            )
            assert r_ev_enrich_bad_t.status == 403

            # Cross-campaign mix: enricher_user has DATA_POLL on c1, only CAMPAIGN_VIEW on c2 (t3)
            r_ev_enrich_mix = await client.post(
                "/api/v1/events/enrich",
                headers=enricher_h,
                json={
                    "campaign_id": "c2",
                    "event": {**sample_event, "target_id": "t3"},
                    "enrichers": ["live_enricher"],
                },
            )
            assert r_ev_enrich_mix.status == 403

            # Fail-closed empty campaign enrichers allowlist blocks live enricher on c3
            r_enr_empty_allowlist = await client.post(
                "/api/v1/routes/simulate",
                headers=enricher_h,
                json={"route_id": "r_no_enr", "events": [sample_event], "run_enrichers": True},
            )
            assert r_enr_empty_allowlist.status == 403

            # P0: Non-admin env interpolation (${...}) rejected in route and template PUT
            r_env_route = await client.put(
                "/api/v1/config/routes/r_env_leak",
                headers=enricher_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                    "update_key": "${EDBRIDGE_SECRET_TOKEN}",
                },
            )
            assert r_env_route.status == 400
            r_env_tpl = await client.put(
                "/api/v1/templates/tpl_env_leak",
                headers=enricher_h,
                json={"campaign_id": "c1", "title": "${EDBRIDGE_SECRET_TOKEN}", "body": "x"},
            )
            assert r_env_tpl.status == 400

            # P1-4: Shared route owned by c2 cannot be overwritten by c1-only ROUTE_MANAGE user
            r_shared_put = await client.put(
                "/api/v1/config/routes/r_shared",
                headers=operator_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_shared_put.status == 403

            # P1-5: Non-admin event-driven route with empty targets rejected
            r_empty_t_put = await client.put(
                "/api/v1/config/routes/r_no_targets",
                headers=operator_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": [],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_empty_t_put.status == 400

            # P1-6: Template colliding with registered plugin formatter rejected (409)
            r_tpl_collide = await client.put(
                "/api/v1/templates/builtin.reserved",
                headers=enricher_h,
                json={"campaign_id": "c1", "title": "Hijack", "body": "bad"},
            )
            assert r_tpl_collide.status == 409

            # Unknown unregistered formatter rejected for non-admin simulation (403)
            r_unknown_fmt = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "does_not_exist_fmt",
                        "campaign_id": "c1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_unknown_fmt.status == 403

            # P1-7: Snapshot during in-progress reload returns last committed snapshot
            bridge._runtime_ready.clear()
            try:
                snap_during_reload = bridge.get_simulation_snapshot()
                assert "r_plain" in snap_during_reload[0].routes
            finally:
                bridge._runtime_ready.set()

            # Payload size limit (>1 MiB -> 413) and route collection cap (>16 enrichers -> 400)
            r_oversize = await client.post(
                "/api/v1/routes/simulate",
                headers={**admin_h, "Content-Type": "application/json"},
                data=("{" + " " * (1024 * 1024 + 32) + "}").encode("utf-8"),
            )
            assert r_oversize.status == 413

            r_too_many_enr = await client.post(
                "/api/v1/routes/simulate",
                headers=admin_h,
                json={
                    "route_id": "big",
                    "route": {
                        "formatter": "tpl_1",
                        "enrichers": [f"e_{i}" for i in range(17)],
                    },
                    "events": [sample_event],
                },
            )
            assert r_too_many_enr.status == 400

            # Operator blocked from draft with no campaign_id
            r_op_no_camp = await client.post(
                "/api/v1/routes/simulate",
                headers=operator_h,
                json={
                    "route_id": "r_plain",
                    "route": {
                        "formatter": "tpl_1",
                        "targets": ["t1"],
                        "destinations": ["d1"],
                    },
                    "events": [sample_event],
                },
            )
            assert r_op_no_camp.status == 403

            # Confirm zero side effects in outbox after all requests
            assert await bridge.state.list_delivery_outbox() == []
    finally:
        await bridge.shutdown()


async def test_audit_wave2_security_and_correctness_regressions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Comprehensive regression suite covering P0-1, P1-1..P1-15, P2-1..P2-5, P3-1..P3-2."""
    from aiohttp.test_utils import TestClient, TestServer

    from edbridge.core.app import BridgeApp
    from edbridge.core.auth import CampaignPermission, Role
    from edbridge.core.config import (
        BridgeConfig,
        CampaignConfig,
        DestinationEntryConfig,
        DestinationGroupConfig,
        RouteEntryConfig,
        TargetEntryConfig,
    )
    from edbridge.core.config_manager import SECRET_FIELD_NAMES
    from edbridge.core.markup import render_html
    from edbridge.core.pipeline import (
        _render_update_key,
        _sanitize_error_text,
        normalize_update_key,
    )
    from edbridge.core.templates import ReportTemplate, render_template_str
    from edbridge.interfaces.http.server import create_web_app

    # 1. P1-09: ALL 18 SECRET_FIELD_NAMES + compound/escaped/1-char/JSON secrets redacted
    for field in sorted(SECRET_FIELD_NAMES):
        secret_val = f"SUPER_SECRET_{field}_987654"
        out = _sanitize_error_text(f'{{"{field}": "{secret_val}"}}')
        assert secret_val not in out, f"Secret field '{field}' leaked in: {out}"
    assert "HOOK_SECRET_VAL" not in _sanitize_error_text(
        '{"my_webhook_url": "https://hooks.example/HOOK_SECRET_VAL"}'
    )
    assert "ESC_SECRET" not in _sanitize_error_text('{"api_token": "a\\"ESC_SECRET"}')
    assert "token=x" not in _sanitize_error_text("auth failed token=x")
    assert "MY_SPACED_VAL" not in _sanitize_error_text("auth failed token = MY_SPACED_VAL")
    assert "MY_JWT_VAL" not in _sanitize_error_text("Authorization: Bearer MY_JWT_VAL")
    assert "MY_TOK_SCHEME" not in _sanitize_error_text("Authorization: Token MY_TOK_SCHEME")
    assert "CANARY_TOK_EQ" not in _sanitize_error_text("Authorization: Token token = CANARY_TOK_EQ")
    assert "BAR_TOK_KV" not in _sanitize_error_text("Authorization: Token foo=BAR_TOK_KV")
    assert "BAR_SPACED" not in _sanitize_error_text("Authorization: Token foo = BAR_SPACED")
    assert "BAZ_QUOTED" not in _sanitize_error_text('Authorization: Token foo="BAR BAZ_QUOTED"')
    assert "CANARY_QTOK" not in _sanitize_error_text('Authorization: Token "token" = CANARY_QTOK')
    assert "CANARY_QAUTH" not in _sanitize_error_text(
        "request 'Authorization': Bearer CANARY_QAUTH"
    )
    assert "secretToken=" not in _sanitize_error_text("Authorization: Bearer secretToken=")
    assert "ABtoken=" not in _sanitize_error_text("Authorization: Basic ABtoken=")

    # 2. P1-10, P1-11 & P1-12: Linear expand_env_vars, full-identity update keys, bounded budget
    import time as _time

    from edbridge.core.config import expand_env_vars

    malformed_env = "${A:-" * 10_000
    t0 = _time.perf_counter()
    assert expand_env_vars(malformed_env, env={}) == malformed_env
    assert (_time.perf_counter() - t0) < 0.25

    long_prefix = "A" * 20_000
    ev_a = InternalEvent(event_type="t.ev", source_id="s", data={"k": long_prefix + "_one"})
    ev_b = InternalEvent(event_type="t.ev", source_id="s", data={"k": long_prefix + "_two"})
    key_a = _render_update_key("{k}", route_id="r", event=ev_a)
    key_b = _render_update_key("{k}", route_id="r", event=ev_b)
    assert key_a and key_b and key_a != key_b
    assert len(key_a) <= 512 and len(key_b) <= 512
    assert key_a == normalize_update_key(long_prefix + "_one")
    assert normalize_update_key("X" * 600 + "1") != normalize_update_key("X" * 600 + "2")
    with pytest.raises(ValueError):
        normalize_update_key("Z" * 1_100_000)
    # P1-12: Whitespace-padded oversized input must NOT bypass byte cap
    with pytest.raises(ValueError):
        normalize_update_key("a" + " " * 1_114_112)

    # Boundary-crossing char budget fixture (200 * 2000 = 400,000 > 262,144 cap)
    big_tpl = "{{#each items}}" + ("Z" * 2000) + "{{/each}}"
    rendered_big = render_template_str(big_tpl, {"items": list(range(200))})
    assert len(rendered_big) == 262_144

    # P1-11: Strict batch budgets raise TemplateBudgetExceededError instead of silent truncation
    from edbridge.core.templates import TemplateBudgetExceededError

    strict_body_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="strict_body",
            name="SB",
            batch_mode="per_event",
            title="T",
            body="{{data.msg}}",
        )
    )
    with pytest.raises(TemplateBudgetExceededError):
        strict_body_fmt.format_batch(
            [
                InternalEvent(event_type="x.ev", source_id="s", data={"msg": "M" * 1200})
                for _ in range(500)
            ]
        )
    strict_title_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="strict_title",
            name="N" * 2000,
            batch_mode="per_event",
            title="",
            body="x",
        )
    )
    with pytest.raises(TemplateBudgetExceededError):
        strict_title_fmt.format_batch(
            [InternalEvent(event_type="x.ev", source_id="s") for _ in range(500)]
        )
    # P1-11: traits.items_rendered must NOT bypass strict batch body accounting
    trait_hijack_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="trait_hijack",
            name="TH",
            batch_mode="per_event",
            title="T",
            body="",
        )
    )
    msgs_hijack = trait_hijack_fmt.format_batch(
        [
            InternalEvent(
                event_type="x.ev",
                source_id="s",
                traits={"items_rendered": "X" * 1101},
            )
            for _ in range(5)
        ]
    )
    assert all(m.description == "" for m in msgs_hijack)
    # P1-11: strict join must raise instead of silently truncating update_key
    strict_join_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="strict_join",
            name="SJ",
            title="T",
            body="x",
            update_key="{{data.items|join:','}}",
        )
    )
    with pytest.raises(TemplateBudgetExceededError):
        strict_join_fmt.format_batch(
            [InternalEvent(event_type="x.ev", source_id="s", data={"items": ["A"] * 600})]
        )
    # Wave 6: _eval_condition & top_list respect strict_budget
    strict_cond_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="strict_cond",
            name="SC",
            title="T",
            body="{{#if data.items|join == 'x'}}yes{{else}}no{{/if}}",
        )
    )
    with pytest.raises(TemplateBudgetExceededError):
        strict_cond_fmt.format_batch(
            [InternalEvent(event_type="x.ev", source_id="s", data={"items": ["A"] * 600})]
        )
    strict_toplist_fmt = TemplateFormatter(
        ReportTemplate(
            template_id="strict_tl",
            name="ST",
            title="T",
            body="{{data.items|top_list}}",
        )
    )
    with pytest.raises(TemplateBudgetExceededError):
        strict_toplist_fmt.format_batch(
            [
                InternalEvent(
                    event_type="x.ev",
                    source_id="s",
                    data={"items": [{"label": "L" * 201, "value": 10}]},
                )
            ]
        )

    # 3. P3-01 & P3-02: Nested inline markup (mentions + code inside spoiler) & anchor hardening
    nested_html = render_html("||[[mention:user:42]] `secret_code`||")
    assert "EDBTOK" not in nested_html and "EDBCODE" not in nested_html
    assert 'class="edb-spoiler"' in nested_html and "@42" in nested_html
    assert "<code>secret_code</code>" in nested_html
    link_with_rel_query = render_html("[go](https://example.com/?rel=1)")
    assert 'target="_blank"' in link_with_rel_query
    assert 'rel="noopener noreferrer"' in link_with_rel_query
    subtext_rel_query = render_html("-# [go](https://example.com/?rel=1)")
    assert 'target="_blank"' in subtext_rel_query
    assert 'rel="noopener noreferrer"' in subtext_rel_query

    # 4. P2-4 & P2-5: Idempotency-first destination plan + preview truncation preserves counts
    class _BurstFormatter(MessageFormatter):
        def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
            return [
                OutboundMessage(
                    title=f"m{i}",
                    description="x",
                    post_mode="update_or_create",
                    update_key="same_upd",
                    idempotency_key="same_idem" if i < 2 else f"id_{i}",
                )
                for i in range(205)
            ]

    reg = PluginRegistry()
    reg.register_sink("mock.sink", _CountingSink())
    reg.register_formatter("burst_fmt", _BurstFormatter())
    dests = {"d1": DestinationEntryConfig(plugin="mock.sink", enabled=True)}
    targets = TargetRegistry()
    targets.register(Target(target_id="t1", plugin="mock.src"))
    state_unit = StateStore(tmp_path / "unit.db")
    await state_unit.initialize()
    try:
        pipe = Pipeline(reg, targets, dests, state_unit)
        # Two messages with IDENTICAL idempotency_key + update_key -> 1 surviving delivery
        class _TwoSameFmt(MessageFormatter):
            def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
                return [
                    OutboundMessage(
                        title="first",
                        post_mode="update_or_create",
                        update_key="u1",
                        idempotency_key="k1",
                    ),
                    OutboundMessage(
                        title="dup",
                        post_mode="update_or_create",
                        update_key="u1",
                        idempotency_key="k1",
                    ),
                ]

        def _make_ev() -> InternalEvent:
            return InternalEvent(event_type="sensor.reading", source_id="mock.src", target_id="t1")

        reg.register_formatter("two_same", _TwoSameFmt())
        r_two = RouteEntryConfig(formatter="two_same", destinations=["d1"])
        sim_two = await pipe.simulate("r_two", r_two, [_make_ev()])
        assert sim_two["destinations"]["total_would_send"] == 1

        # >200 messages -> previews truncated to 200, totals preserved as 205
        # P2-04: Message #201 failing format fit MUST report fit_ok=False!
        class _Fail201Formatter(MessageFormatter):
            def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
                return [
                    OutboundMessage(
                        title=f"m{i}",
                        description=("X" * 5000) if i == 200 else "ok",
                    )
                    for i in range(205)
                ]

        reg.register_formatter("fail201_fmt", _Fail201Formatter())
        r_burst = RouteEntryConfig(formatter="burst_fmt", destinations=["d1"])
        sim_burst = await pipe.simulate("r_burst", r_burst, [_make_ev()])
        assert sim_burst["messages_out"] == 205
        assert sim_burst["previews_truncated"] is True
        assert sim_burst["formatting"]["count"] == 205
        assert sim_burst["formatting"]["previews_shown"] == 200
        assert len(sim_burst["formatting"]["previews"]) == 200
        r_f201 = RouteEntryConfig(formatter="fail201_fmt", destinations=["d1"])
        sim_f201 = await pipe.simulate(
            "r_f201",
            r_f201,
            [_make_ev()],
            format_spec_resolver=lambda _d: DestinationFormatSpec(
                sink_type="mock.sink", label="M", markup="plain", max_body_chars=100
            ),
        )
        d1_f201 = sim_f201["destinations"]["resolved"][0]
        assert d1_f201["fit_ok"] is False
        assert len(d1_f201["errors"]) >= 1

        # P2-3: Non-copyable filters.extra fails safely without escaping
        class _UnCopyable:
            def __deepcopy__(self, memo: Any) -> Any:
                raise RuntimeError("secret_token=LEAK999 cannot copy")

        class _PassFilter(EventFilter):
            def matches(self, event: InternalEvent, config: dict[str, Any] | None = None) -> bool:
                return True

        reg.register_filter("f_pass", _PassFilter())
        r_bad_copy = RouteEntryConfig(
            formatter="two_same", custom_filters=["f_pass"], destinations=["d1"]
        )
        r_bad_copy.filters.extra["bad"] = _UnCopyable()
        assert pipe.matches_event(r_bad_copy, _make_ev()) is False
        diag = pipe.diagnose_match(r_bad_copy, _make_ev())
        assert diag["matched"] is False
        assert "LEAK999" not in str(diag)

        # P2-11: Poll-only route bound to t1 rejects t2 even with apply_filters=True
        r_poll_only = RouteEntryConfig(
            mode="timed",
            action="poll",
            interval_seconds=60.0,
            targets=[],
            poll_targets=["t1"],
            formatter="two_same",
            destinations=["d1"],
        )
        diag_poll_wrong = pipe.diagnose_match(
            r_poll_only,
            InternalEvent(event_type="sensor.reading", source_id="mock.src", target_id="t2"),
            apply_filters=True,
        )
        assert diag_poll_wrong["matched"] is False
        assert any(
            c["name"] == "target_scope" and c["passed"] is False
            for c in diag_poll_wrong["checks"]
        )
    finally:
        await state_unit.close()

    # 5. HTTP & persistence tests (P0-1, P1-1..P1-11, P2-1)
    cfg_path = tmp_path / "wave2_config.yaml"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "wave2.db")),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
        plugins={"webhook": PluginEntryConfig(enabled=True)},
        targets={
            "t1": TargetEntryConfig(plugin="manual", enabled=True),
            "t2": TargetEntryConfig(plugin="manual", enabled=True),
        },
        destinations={
            "d1": DestinationEntryConfig(
                plugin="webhook.generic",
                enabled=True,
                settings={"url": "https://example.invalid/hook1"},
            ),
            "d2": DestinationEntryConfig(
                plugin="webhook.generic",
                enabled=True,
                settings={"url": "https://example.invalid/hook2"},
            ),
        },
        destination_groups={
            "grp_split": DestinationGroupConfig(destinations=["d1", "d2"]),
            "grp_unowned": DestinationGroupConfig(destinations=["d1"]),
        },
        campaigns={
            "c1": CampaignConfig(
                name="C1",
                targets=["t1", "t2"],
                destinations=["d1", "d2"],
                destination_groups=["grp_split"],
                routes=["r_digest_ev", "r_shared", "r_dangling_ref"],
                templates=["tpl_1", "tpl_dangling"],
                enrichers=[],
            ),
            "c2": CampaignConfig(
                name="C2",
                targets=["t2"],
                destinations=["d2"],
                destination_groups=[],
                routes=["r_shared", "r_c2_dangling_fmt"],
                templates=["tpl_2"],
                enrichers=[],
            ),
        },
        templates={
            "tpl_1": ReportTemplate(
                template_id="tpl_1",
                name="T1",
                campaign_id="c1",
                batch_mode="per_event",
                title="T1",
                body="ok",
            ).model_dump(mode="json"),
            "tpl_2": ReportTemplate(
                template_id="tpl_2", name="T2", campaign_id="c2", title="T2", body="ok"
            ).model_dump(mode="json"),
        },
        routes={
            "r_digest_ev": RouteEntryConfig(
                mode="event_driven",
                action="digest",
                campaign_id="c1",
                targets=["t1"],
                formatter="tpl_1",
                destinations=["d1"],
            ),
            "r_c1_partial": RouteEntryConfig(
                mode="event_driven",
                campaign_id="c1",
                targets=["t1", "t2"],
                formatter="tpl_1",
                destinations=["d1"],
            ),
            "r_shared": RouteEntryConfig(
                mode="event_driven",
                campaign_id="c1",
                targets=["t1", "t2"],
                formatter="tpl_1",
                destinations=["d1", "d2"],
            ),
            "r_c2_dangling_fmt": RouteEntryConfig(
                mode="event_driven",
                campaign_id="c2",
                targets=["t2"],
                formatter="missing_c2_tpl",
                destinations=["d2"],
            ),
        },
    )

    import yaml

    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    bridge = BridgeApp(cfg, plugins=get_builtin_plugins(), config_path=cfg_path)
    await bridge.startup(start_sources=False)
    try:
        admin = await bridge.auth.create_user("admin", "AdminPass123!", role=Role.ADMIN)
        member = await bridge.auth.create_user("member", "MemberPass123!", role=Role.MEMBER)
        await bridge.auth.set_campaign_membership(
            member.user_id,
            "c1",
            permissions=[
                CampaignPermission.CAMPAIGN_VIEW.value,
                CampaignPermission.CAMPAIGN_MANAGE.value,
                CampaignPermission.ROUTE_MANAGE.value,
                CampaignPermission.CARD_CREATE.value,
                CampaignPermission.CARD_EDIT.value,
                CampaignPermission.CARD_DELETE.value,
            ],
            allowed_targets=["t1"],
            allowed_destinations=["d1"],
        )
        # Second campaign grants d2 (NOT d1) — grp_split=[d1,d2] belongs to c1 only!
        await bridge.auth.set_campaign_membership(
            member.user_id,
            "c2",
            permissions=[CampaignPermission.CAMPAIGN_VIEW.value],
            allowed_targets=["t2"],
            allowed_destinations=["d2"],
        )
        mem_tok = await bridge.auth.create_session(member.user_id)
        adm_tok = await bridge.auth.create_session(admin.user_id)
        mem_h = {"Cookie": f"edbridge_session={mem_tok}"}
        adm_h = {"Cookie": f"edbridge_session={adm_tok}"}

        http_app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(http_app)) as client:
            # P0-1: URL path IDs & route/template/campaign bodies reject ${...} for non-admin
            r_url_route = await client.put(
                "/api/v1/config/routes/${SECRET_VAR}",
                headers=mem_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_url_route.status in (400, 404)
            assert "${SECRET_VAR}" not in bridge.config.routes
            r_body_route = await client.put(
                "/api/v1/config/routes/r_env_body",
                headers=mem_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                    "update_key": "${SECRET_VAR}",
                },
            )
            assert r_body_route.status == 400
            r_url_tpl = await client.put(
                "/api/v1/templates/${SECRET_VAR}",
                headers=mem_h,
                json={"campaign_id": "c1", "title": "x", "body": "y"},
            )
            assert r_url_tpl.status in (400, 404)
            r_body_tpl = await client.put(
                "/api/v1/templates/tpl_env_body",
                headers=mem_h,
                json={"campaign_id": "c1", "title": "${SECRET_VAR}", "body": "y"},
            )
            assert r_body_tpl.status == 400
            r_camp_env = await client.put(
                "/api/v1/campaigns/c1",
                headers=mem_h,
                json={"name": "${SECRET_VAR}", "targets": ["t1"], "destinations": ["d1"]},
            )
            assert r_camp_env.status == 400
            r_camp_vars = await client.put(
                "/api/v1/campaigns/c1",
                headers=mem_h,
                json={
                    "name": "C1",
                    "targets": ["t1"],
                    "destinations": ["d1"],
                    "variables": {"secret": "${SECRET_VAR}"},
                },
            )
            assert r_camp_vars.status == 400

            # P1-2: Campaign projection strips hidden t2, d2, grp_split AND cross-campaign union
            # does NOT leak grp_split in /resources or /campaigns
            r_res = await client.get("/api/v1/resources", headers=mem_h)
            assert r_res.status == 200
            res_data = await r_res.json()
            assert "grp_split" not in res_data["destination_groups"]
            c1_proj = next(c for c in res_data["campaigns"] if c["campaign_id"] == "c1")
            assert c1_proj["targets"] == ["t1"]
            assert c1_proj["destinations"] == ["d1"]
            assert "grp_split" not in c1_proj["destination_groups"]

            # P1-3: Non-admin campaign update cannot attach unowned group or add enrichers
            r_grp_att = await client.put(
                "/api/v1/campaigns/c1",
                headers=mem_h,
                json={
                    "name": "C1",
                    "targets": ["t1", "t2"],
                    "destinations": ["d1", "d2"],
                    "destination_groups": ["grp_split", "grp_unowned"],
                    "routes": ["r_digest_ev", "r_shared", "r_dangling_ref"],
                    "templates": ["tpl_1", "tpl_dangling"],
                },
            )
            assert r_grp_att.status == 403
            r_enr_att = await client.put(
                "/api/v1/campaigns/c1",
                headers=mem_h,
                json={
                    "name": "C1",
                    "targets": ["t1", "t2"],
                    "destinations": ["d1", "d2"],
                    "destination_groups": ["grp_split"],
                    "routes": ["r_digest_ev", "r_shared", "r_dangling_ref"],
                    "templates": ["tpl_1", "tpl_dangling"],
                    "enrichers": ["live_enr"],
                },
            )
            assert r_enr_att.status == 403

            # P2-1: Invalid trigger boolean returns 400 even for unknown route/campaign
            r_bad_bool_missing = await client.post(
                "/api/v1/routes/nonexistent_route/trigger",
                headers=mem_h,
                json={"dry_run": "yes"},
            )
            assert r_bad_bool_missing.status == 400
            r_bad_bool_camp = await client.post(
                "/api/v1/campaigns/nonexistent_camp/trigger",
                headers=mem_h,
                json={"dry_run": 1},
            )
            assert r_bad_bool_camp.status == 400

            # P1-4: Event-driven digest route with empty buffer WILL poll -> denied without
            # DATA_POLL/CARD_SEND on dry-run trigger
            r_trig_dig = await client.post(
                "/api/v1/routes/r_digest_ev/trigger",
                headers=mem_h,
                json={"dry_run": True},
            )
            assert r_trig_dig.status == 403

            # P1-5: event_driven with poll_targets only & timed digest with empty targets rejected
            r_poll_only = await client.put(
                "/api/v1/config/routes/r_poll_only",
                headers=mem_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": [],
                    "poll_targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_poll_only.status == 400
            r_timed_dig = await client.put(
                "/api/v1/config/routes/r_timed_dig",
                headers=mem_h,
                json={
                    "mode": "timed",
                    "action": "digest",
                    "interval_seconds": 60,
                    "campaign_id": "c1",
                    "targets": [],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_timed_dig.status == 400

            # P1-7: Shared route delete, pause, and resume all require ROUTE_MANAGE on ALL owners
            r_del_sh = await client.delete("/api/v1/config/routes/r_shared", headers=mem_h)
            assert r_del_sh.status == 403
            r_pause_sh = await client.post("/api/v1/routes/r_shared/pause", headers=mem_h)
            assert r_pause_sh.status == 403
            r_res_sh = await client.post("/api/v1/routes/r_shared/resume", headers=mem_h)
            assert r_res_sh.status == 403

            # P1-8: Creating missing template referenced by c2 route formatter is blocked (403)
            r_hijack_fmt = await client.put(
                "/api/v1/templates/missing_c2_tpl",
                headers=mem_h,
                json={"campaign_id": "c1", "title": "Hijack", "body": "x"},
            )
            assert r_hijack_fmt.status == 403

            # P1-6: Buffered event for target t2 is dropped when r_digest_ev only binds targets=[t1]
            fp_digest = bridge.scheduler._binding_fingerprint(
                "r_digest_ev", cfg.routes["r_digest_ev"]
            )
            stale_ev = InternalEvent(event_type="x.ev", source_id="s", target_id="t2")
            await bridge.state.buffer_event(
                "r_digest_ev", stale_ev.model_dump_json(), binding_fingerprint=fp_digest
            )
            flush_res = await bridge.scheduler._flush_buffer(
                "r_digest_ev", cfg.routes["r_digest_ev"], TriggerMode.MANUAL, dry_run=False
            )
            assert flush_res.status == "skipped"
            assert await bridge.state.count_buffered_events("r_digest_ev") == 0

            # P1-04: Legacy buffered event with EMPTY binding_fingerprint is dropped as stale
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint="",
            )
            res_empty_fp = await bridge.scheduler._flush_buffer(
                "r_digest_ev", cfg.routes["r_digest_ev"], TriggerMode.MANUAL, dry_run=False
            )
            assert res_empty_fp.status == "skipped"
            assert await bridge.state.count_buffered_events("r_digest_ev") == 0

            # P1-02: GET /api/v1/routes projects exact single-campaign targets/destinations
            r_routes = await client.get("/api/v1/routes", headers=mem_h)
            assert r_routes.status == 200
            routes_data = await r_routes.json()
            r_shared_view = next(
                (r for r in routes_data.get("routes", []) if r["route_id"] == "r_shared"),
                None,
            )
            assert r_shared_view is not None
            assert r_shared_view["campaign_id"] == "c1"
            assert r_shared_view["targets"] == ["t1"]
            assert r_shared_view["destinations"] == ["d1"]

            # P1-14: Saving projected campaign preserves hidden bindings (t2, d2, grp_split)
            # AND replacing a partially-projected route (r_shared) is blocked with 403
            r_save_camp = await client.put(
                "/api/v1/campaigns/c1",
                headers=mem_h,
                json={
                    "name": "C1 Renamed",
                    "description": "Updated by restricted manager",
                    "targets": ["t1"],
                    "destinations": ["d1"],
                    "destination_groups": [],
                    "routes": ["r_digest_ev", "r_shared"],
                    "templates": ["tpl_1"],
                    "enrichers": [],
                },
            )
            assert r_save_camp.status == 200
            saved_c1 = bridge.config.campaigns["c1"]
            assert saved_c1.name == "C1 Renamed"
            assert set(saved_c1.targets) == {"t1", "t2"}
            assert set(saved_c1.destinations) == {"d1", "d2"}
            assert "grp_split" in saved_c1.destination_groups

            # P2-08: Replace a c1-only route (r_c1_partial) that has hidden target t2 -> 403
            r_replace_partial = await client.put(
                "/api/v1/config/routes/r_c1_partial",
                headers=mem_h,
                json={
                    "mode": "event_driven",
                    "campaign_id": "c1",
                    "targets": ["t1"],
                    "formatter": "tpl_1",
                    "destinations": ["d1"],
                },
            )
            assert r_replace_partial.status == 403
            assert "outside your permissions" in (await r_replace_partial.text()).lower()

            # P2-05: Stale expected_enrichers on saved-route live simulation returns 409
            r_stale_enr = await client.post(
                "/api/v1/routes/simulate",
                headers=adm_h,
                json={
                    "route_id": "r_digest_ev",
                    "events": [
                        {"event_type": "x.ev", "source_id": "s", "target_id": "t1"}
                    ],
                    "run_enrichers": True,
                    "expected_enrichers": ["drifted_enricher"],
                },
            )
            assert r_stale_enr.status == 409

            # P1-01 + P1-13 + P2-09: 501 per_event digest rows (501st has auto_post=False)
            # triggered manually by scoped caller MUST deliver all 501 via automatic continuation,
            # while leaving an unrelated out-of-scope row untouched and preserving debounce timers.
            orig_wh_sink = bridge.registry.sinks.get("webhook.generic")
            fast_sink = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = fast_sink
            try:
                fp_d = bridge.scheduler._binding_fingerprint(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"]
                )
                for idx_ev in range(501):
                    meta = {"auto_post": False} if idx_ev == 500 else {}
                    await bridge.state.buffer_event(
                        "r_digest_ev",
                        InternalEvent(
                            event_type="x.ev",
                            source_id="s",
                            target_id="t1",
                            data={"n": idx_ev},
                            metadata=meta,
                        ).model_dump_json(),
                        binding_fingerprint=fp_d,
                    )
                res_chunk1 = await bridge.scheduler.trigger_route(
                    "r_digest_ev",
                    dry_run=False,
                    allow_poll=False,
                    triggered_by="scoped_user",
                    allowed_targets_override=frozenset({"t1"}),
                )
                assert res_chunk1.status == "ok"
                assert res_chunk1.outbox_recorded is True
                assert res_chunk1.messages_out == 500
                assert await bridge.state.count_buffered_events("r_digest_ev") == 1
                # A1: Insert a NEW row #502 (auto_post=False) AFTER chunk 1; manual continuation
                # MUST NOT adopt future arrivals beyond the initial snapshot max_row_id!
                await bridge.state.buffer_event(
                    "r_digest_ev",
                    InternalEvent(
                        event_type="x.ev",
                        source_id="s",
                        target_id="t1",
                        data={"n": 9999},
                        metadata={"auto_post": False},
                    ).model_dump_json(),
                    binding_fingerprint=fp_d,
                )
                # P1-13: Schedule a competing debounce timer; manual continuation must win
                bridge.scheduler._schedule_debounce(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"], delay_seconds=0.01
                )
                # Wait for automatic continuation timer to fire with preserved MANUAL + scope
                for _ in range(200):
                    if len(fast_sink.calls) >= 501:
                        break
                    await asyncio.sleep(0.05)
                assert len(fast_sink.calls) == 501
                # Future row #502 (auto_post=False) must NOT be delivered by manual continuation
                assert await bridge.state.count_buffered_events("r_digest_ev") == 1
                await bridge.state.clear_buffered_events("r_digest_ev")
                # A3: 500 per_event buffered rows with 1200-char body bisect & drain cleanly
                orig_tpl_fmt = bridge.registry.formatters.get("tpl_1")
                bridge.registry.formatters["tpl_1"] = TemplateFormatter(
                    ReportTemplate(
                        template_id="tpl_1",
                        name="T1",
                        campaign_id="c1",
                        batch_mode="per_event",
                        title="T1",
                        body="{{data.msg}}",
                    )
                )
                fast_sink.calls.clear()
                try:
                    for idx_big in range(500):
                        await bridge.state.buffer_event(
                            "r_digest_ev",
                            InternalEvent(
                                event_type="x.ev",
                                source_id="s",
                                target_id="t1",
                                data={"msg": "B" * 1200, "n": idx_big},
                            ).model_dump_json(),
                            binding_fingerprint=fp_d,
                        )
                    res_bisect = await bridge.scheduler.trigger_route(
                        "r_digest_ev", dry_run=False, allow_poll=False
                    )
                    assert res_bisect.status == "ok"
                    assert res_bisect.messages_out < 500
                    for _ in range(600):
                        if (
                            await bridge.state.count_buffered_events("r_digest_ev") == 0
                            and len(fast_sink.calls) >= 500
                        ):
                            break
                        await asyncio.sleep(0.05)
                    assert await bridge.state.count_buffered_events("r_digest_ev") == 0
                    assert len(fast_sink.calls) == 500
                finally:
                    if orig_tpl_fmt is not None:
                        bridge.registry.formatters["tpl_1"] = orig_tpl_fmt
            finally:
                if orig_wh_sink is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_sink

            # P2-09: Scoped manual trigger with 0 eligible rows preserves existing debounce timer
            bridge.scheduler._schedule_debounce(
                "r_digest_ev", bridge.config.routes["r_digest_ev"], delay_seconds=60.0
            )
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint=fp_d,
            )
            res_none_eligible = await bridge.scheduler.trigger_route(
                "r_digest_ev",
                dry_run=False,
                allow_poll=False,
                allowed_targets_override=frozenset({"t_other"}),
            )
            assert res_none_eligible.status == "skipped"
            assert "r_digest_ev" in bridge.scheduler._debounce_timers
            assert await bridge.state.count_buffered_events("r_digest_ev") == 1
            await bridge.state.clear_buffered_events("r_digest_ev")
            timer_id = bridge.scheduler._debounce_timers.pop("r_digest_ev", None)
            if timer_id:
                bridge.timers.cancel(timer_id)

            # P1-02: c2-only member cannot view r_shared history or deliveries (eff campaign=c1)
            c2_only = await bridge.auth.create_user("c2only", "C2Pass12345!", role=Role.MEMBER)
            await bridge.auth.set_campaign_membership(
                c2_only.user_id,
                "c2",
                permissions=[
                    CampaignPermission.CAMPAIGN_VIEW.value,
                    CampaignPermission.CARD_SEND.value,
                ],
                allowed_targets=["t2"],
                allowed_destinations=["d2"],
            )
            c2_tok = await bridge.auth.create_session(c2_only.user_id)
            c2_h = {"Cookie": f"edbridge_session={c2_tok}"}
            await bridge.state.record_run(
                run_id="run-shared-1",
                route_id="r_shared",
                trigger_mode=TriggerMode.MANUAL.value,
                status="ok",
                events_in=1,
                messages_out=1,
                duration_ms=1.0,
            )
            r_hist_c2 = await client.get("/api/v1/history?route_id=r_shared", headers=c2_h)
            assert r_hist_c2.status == 200
            assert (await r_hist_c2.json())["history"] == []
            enq_sh = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_shared",
                        "destination_id": "d2",
                        "message": OutboundMessage(title="secret", description="x").model_dump(
                            mode="json"
                        ),
                        "status": "dead_letter",
                    }
                ]
            )
            did_sh = enq_sh[0][0]
            assert did_sh is not None
            r_deliv_c2 = await client.get("/api/v1/deliveries", headers=c2_h)
            assert r_deliv_c2.status == 200
            assert all(
                it["delivery_id"] != did_sh for it in (await r_deliv_c2.json())["deliveries"]
            )
            r_ret_c2 = await client.post(f"/api/v1/deliveries/{did_sh}/retry", headers=c2_h)
            assert r_ret_c2.status == 403
            r_dis_c2 = await client.delete(f"/api/v1/deliveries/{did_sh}", headers=c2_h)
            assert r_dis_c2.status == 403

            # P1-02: Provenance campaign_id stays bound to c1 even if route reassigned to c2
            await bridge.state.record_run(
                run_id="run-prov-c1",
                route_id="r_c2_dangling_fmt",
                campaign_id="c1",
                trigger_mode=TriggerMode.MANUAL.value,
                status="ok",
                events_in=1,
                messages_out=1,
                duration_ms=1.0,
            )
            r_hist_prov = await client.get(
                "/api/v1/history?route_id=r_c2_dangling_fmt", headers=c2_h
            )
            assert r_hist_prov.status == 200
            assert all(
                row["run_id"] != "run-prov-c1" for row in (await r_hist_prov.json())["history"]
            )

            # A5: Member restricted to t1 on d1 cannot see/retry/dismiss t2 delivery on d1
            enq_t2 = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(title="t2-secret", description="x").model_dump(
                            mode="json"
                        ),
                        "events": [
                            InternalEvent(
                                event_type="x.ev", source_id="s", target_id="t2"
                            ).model_dump(mode="json")
                        ],
                        "status": "dead_letter",
                    }
                ]
            )
            did_t2 = enq_t2[0][0]
            assert did_t2 is not None
            r_deliv_t1 = await client.get("/api/v1/deliveries", headers=mem_h)
            assert r_deliv_t1.status == 200
            assert all(
                it["delivery_id"] != did_t2 for it in (await r_deliv_t1.json())["deliveries"]
            )
            r_ret_t2 = await client.post(f"/api/v1/deliveries/{did_t2}/retry", headers=mem_h)
            assert r_ret_t2.status == 403
            r_dis_t2 = await client.delete(f"/api/v1/deliveries/{did_t2}", headers=mem_h)
            assert r_dis_t2.status == 403

            # A4: Coalescing update bumping seq causes stale expected_seq retry/dismiss to reject
            enq_seq1 = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(
                            title="v1",
                            description="x",
                            post_mode="update_or_create",
                            update_key="seq-race-key",
                        ).model_dump(mode="json"),
                        "status": "pending",
                    }
                ]
            )
            did_seq = enq_seq1[0][0]
            assert did_seq is not None
            item_v1 = await bridge.state.get_delivery_outbox_item(did_seq)
            assert item_v1 is not None
            old_seq = int(item_v1["seq"])
            await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_shared",
                        "campaign_id": "c2",
                        "destination_id": "d1",
                        "message": OutboundMessage(
                            title="v2",
                            description="y",
                            post_mode="update_or_create",
                            update_key="seq-race-key",
                        ).model_dump(mode="json"),
                        "status": "pending",
                    }
                ]
            )
            retry_stale = await bridge.retry_delivery_now(did_seq, expected_seq=old_seq)
            assert retry_stale.get("conflict") is True
            assert "item" not in retry_stale
            assert (await bridge.dismiss_delivery(did_seq, expected_seq=old_seq)) is False

            # Wave 7 P1-03: HTTP 409 on coalesced cross-campaign retry never leaks replacement item
            c1_tok_all = await bridge.auth.create_user("c1all", "C1Pass12345!", role=Role.MEMBER)
            await bridge.auth.set_campaign_membership(
                c1_tok_all.user_id,
                "c1",
                permissions=[
                    CampaignPermission.CAMPAIGN_VIEW.value,
                    CampaignPermission.CARD_SEND.value,
                ],
                allowed_targets=["t1"],
                allowed_destinations=["d1"],
            )
            c1_sess = await bridge.auth.create_session(c1_tok_all.user_id)
            c1_h = {"Cookie": f"edbridge_session={c1_sess}"}
            enq_leak = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(
                            title="c1-v1",
                            description="orig",
                            post_mode="update_or_create",
                            update_key="cross-camp-leak-key",
                        ).model_dump(mode="json"),
                        "status": "pending",
                    }
                ]
            )
            did_leak = enq_leak[0][0]
            assert did_leak is not None
            orig_retry_now = bridge.retry_delivery_now

            async def _coalesce_then_retry(did: str, **kw: Any) -> dict[str, Any]:
                await bridge.state.enqueue_outbound(
                    [
                        {
                            "route_id": "r_shared",
                            "campaign_id": "c2",
                            "destination_id": "d1",
                            "message": OutboundMessage(
                                title="C2_TOP_SECRET",
                                description="CROSS_CAMP_BODY",
                                post_mode="update_or_create",
                                update_key="cross-camp-leak-key",
                            ).model_dump(mode="json"),
                            "events": [
                                InternalEvent(
                                    event_type="x.ev", source_id="s", target_id="t2"
                                ).model_dump(mode="json")
                            ],
                            "status": "pending",
                        }
                    ]
                )
                return await orig_retry_now(did, **kw)

            bridge.retry_delivery_now = _coalesce_then_retry  # type: ignore[method-assign]
            try:
                r_leak = await client.post(
                    f"/api/v1/deliveries/{did_leak}/retry", headers=c1_h
                )
                assert r_leak.status == 409
                leak_text = await r_leak.text()
                assert "C2_TOP_SECRET" not in leak_text
                assert "CROSS_CAMP_BODY" not in leak_text
                assert '"item"' not in leak_text
            finally:
                bridge.retry_delivery_now = orig_retry_now  # type: ignore[method-assign]

            # Wave 7 P1-04 & P1-05: NULL provenance and target-restricted history fail closed
            await bridge.state.record_run(
                run_id="run-null-camp",
                route_id="r_c2_dangling_fmt",
                campaign_id=None,
                targets=["t2"],
                trigger_mode=TriggerMode.MANUAL.value,
                status="error",
                events_in=1,
                messages_out=0,
                duration_ms=1.0,
                error="hidden-null-camp-err",
            )
            r_hist_null = await client.get(
                "/api/v1/history?route_id=r_c2_dangling_fmt", headers=c2_h
            )
            assert r_hist_null.status == 200
            assert all(
                row["run_id"] != "run-null-camp"
                for row in (await r_hist_null.json())["history"]
            )
            await bridge.state.record_run(
                run_id="run-c1-t2",
                route_id="r_digest_ev",
                campaign_id="c1",
                targets=["t2"],
                trigger_mode=TriggerMode.MANUAL.value,
                status="error",
                events_in=1,
                messages_out=0,
                duration_ms=1.0,
                triggered_by="secret-op",
                error="t2-only-error",
            )
            await bridge.state.record_run(
                run_id="run-c1-t1",
                route_id="r_digest_ev",
                campaign_id="c1",
                targets=["t1"],
                trigger_mode=TriggerMode.MANUAL.value,
                status="ok",
                events_in=1,
                messages_out=1,
                duration_ms=1.0,
            )
            await bridge.state.record_run(
                run_id="run-c1-legacy-null-targets",
                route_id="r_digest_ev",
                campaign_id="c1",
                targets=None,
                trigger_mode=TriggerMode.MANUAL.value,
                status="ok",
                events_in=1,
                messages_out=1,
                duration_ms=1.0,
            )
            r_hist_t1 = await client.get("/api/v1/history?route_id=r_digest_ev", headers=mem_h)
            assert r_hist_t1.status == 200
            t1_run_ids = {row["run_id"] for row in (await r_hist_t1.json())["history"]}
            assert "run-c1-t1" in t1_run_ids
            assert "run-c1-t2" not in t1_run_ids
            assert "run-c1-legacy-null-targets" not in t1_run_ids
            # Unknown formatter records campaign_id & targets (never NULL)
            bad_fmt_route = bridge.config.routes["r_digest_ev"].model_copy(
                update={"formatter": "nonexistent_fmt_w7"}
            )
            res_bad_fmt = await bridge.pipeline.execute(
                "r_digest_ev",
                bad_fmt_route,
                [InternalEvent(event_type="x.ev", source_id="s", target_id="t1")],
                trigger_mode=TriggerMode.MANUAL,
            )
            assert res_bad_fmt.status == "error"
            hist_bad = await bridge.state.get_run_history(limit=20, route_id="r_digest_ev")
            bad_row = next(r for r in hist_bad if r["run_id"] == res_bad_fmt.run_id)
            assert bad_row["campaign_id"] == "c1"
            assert json.loads(bad_row["targets_json"]) == ["t1"]

            # Wave 7 P1-08: Budget dead letter is non-retryable (400, no sink call) & dismissable
            dl_ev = InternalEvent(
                event_type="x.ev",
                source_id="s",
                target_id="t1",
                data={"msg": "Z" * 530_000},
            )
            dl_row_id = await bridge.state.buffer_event(
                "r_digest_ev", dl_ev.model_dump_json(), binding_fingerprint=fp_d
            )
            assert await bridge.pipeline.record_budget_dead_letter(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                dl_ev,
                "Template budget exceeded",
                consume_buffer=("r_digest_ev", [dl_row_id]),
            )
            all_dl = await bridge.list_delivery_outbox(statuses=["dead_letter"], limit=50)
            budget_dl = next(
                it
                for it in all_dl
                if (it.get("message") or {}).get("extensions", {}).get("non_retryable") is True
            )
            budget_did = budget_dl["delivery_id"]
            orig_wh_dl = bridge.registry.sinks.get("webhook.generic")
            dl_sink = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = dl_sink
            try:
                r_ret_dl = await client.post(
                    f"/api/v1/deliveries/{budget_did}/retry", headers=adm_h
                )
                assert r_ret_dl.status == 400
                assert (await r_ret_dl.json()).get("non_retryable") is True
                assert dl_sink.calls == []
                r_dis_dl = await client.delete(
                    f"/api/v1/deliveries/{budget_did}", headers=adm_h
                )
                assert r_dis_dl.status == 200
            finally:
                if orig_wh_dl is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_dl

            # Wave 7 P2-02: Status-only concurrent change (same seq) returns 409 on retry/dismiss
            enq_stat = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(title="st1", description="x").model_dump(
                            mode="json"
                        ),
                        "status": "pending",
                    }
                ]
            )
            did_stat = enq_stat[0][0]
            assert did_stat is not None
            orig_retry_st = bridge.retry_delivery_now

            async def _claim_then_retry(did: str, **kw: Any) -> dict[str, Any]:
                await bridge.state.claim_due_deliveries(delivery_ids=[did], limit=1)
                return await orig_retry_st(did, **kw)

            bridge.retry_delivery_now = _claim_then_retry  # type: ignore[method-assign]
            try:
                r_st_ret = await client.post(
                    f"/api/v1/deliveries/{did_stat}/retry", headers=adm_h
                )
                assert r_st_ret.status == 409
            finally:
                bridge.retry_delivery_now = orig_retry_st  # type: ignore[method-assign]
            enq_stat2 = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(title="st2", description="x").model_dump(
                            mode="json"
                        ),
                        "status": "pending",
                    }
                ]
            )
            did_stat2 = enq_stat2[0][0]
            assert did_stat2 is not None
            orig_dismiss_st = bridge.dismiss_delivery

            async def _dismiss_first_then_call(did: str, **kw: Any) -> bool:
                await orig_dismiss_st(did)
                return await orig_dismiss_st(did, **kw)

            bridge.dismiss_delivery = _dismiss_first_then_call  # type: ignore[method-assign]
            try:
                r_st_dis = await client.delete(
                    f"/api/v1/deliveries/{did_stat2}", headers=adm_h
                )
                assert r_st_dis.status == 409
            finally:
                bridge.dismiss_delivery = orig_dismiss_st  # type: ignore[method-assign]

            # Wave 7 P1-01 & P1-02: Redaction regressions & truncated JSON buffer warning
            from edbridge.core.pipeline import _sanitize_error_text

            assert "CANARY" not in _sanitize_error_text("token = Bearer CANARY")
            assert "CANARY2" not in _sanitize_error_text("api_key: Basic CANARY2")
            assert "CANARY3" not in _sanitize_error_text('token = Token "CANARY3"')
            assert "CANARY_ESC" not in _sanitize_error_text('{\\"token\\": \\"CANARY_ESC\\"}')
            assert "CANARY_QTOK" not in _sanitize_error_text(
                'Authorization: Token "token" = CANARY_QTOK'
            )
            sanitized_mixed = _sanitize_error_text('{"token": "CANARY_1", "safe": "keep"}')
            assert "CANARY_1" not in sanitized_mixed and "keep" in sanitized_mixed
            await bridge.state.buffer_event(
                "r_digest_ev", '{"token": "CANARY_1', binding_fingerprint=fp_d
            )
            with caplog.at_level("WARNING"):
                await bridge.scheduler._flush_buffer(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.MANUAL
                )
            assert "CANARY_1" not in caplog.text

            # Wave 7 P1-07: Changing poll_targets changes binding fingerprint
            from edbridge.core.scheduler import compute_route_binding_fingerprint

            r_poll_a = bridge.config.routes["r_digest_ev"].model_copy(
                update={"targets": [], "poll_targets": ["t1"]}
            )
            r_poll_b = bridge.config.routes["r_digest_ev"].model_copy(
                update={"targets": [], "poll_targets": ["t2"]}
            )
            fp_pa = compute_route_binding_fingerprint(
                "r_digest_ev", r_poll_a, "c1", bridge.config.campaigns["c1"]
            )
            fp_pb = compute_route_binding_fingerprint(
                "r_digest_ev", r_poll_b, "c1", bridge.config.campaigns["c1"]
            )
            assert fp_pa != fp_pb
            # Removing unrelated campaign target t2 preserves poll_targets=[t1] fingerprint
            c1_only_t1 = bridge.config.campaigns["c1"].model_copy(update={"targets": ["t1"]})
            assert fp_pa == compute_route_binding_fingerprint(
                "r_digest_ev", r_poll_a, "c1", c1_only_t1
            )

            # Wave 7 P1-06: Disjoint manual continuations queue FIFO & auto_post=False is retained
            r_multi = bridge.config.routes["r_digest_ev"].model_copy(
                update={"targets": ["t1", "t2"]}
            )
            fp_m = bridge.scheduler._binding_fingerprint("r_multi_w7", r_multi)
            orig_tpl_m = bridge.registry.formatters.get("tpl_1")
            bridge.registry.formatters["tpl_1"] = TemplateFormatter(
                ReportTemplate(
                    template_id="tpl_1",
                    name="T1",
                    campaign_id="c1",
                    batch_mode="per_event",
                    title="T1",
                    body="{{data.msg}}",
                )
            )
            orig_wh_m = bridge.registry.sinks.get("webhook.generic")
            sink_m = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = sink_m
            try:
                for i in range(2):
                    await bridge.state.buffer_event(
                        "r_multi_w7",
                        InternalEvent(
                            event_type="x.ev",
                            source_id="s",
                            target_id="t1",
                            data={"msg": "A" * 270_000, "i": i},
                        ).model_dump_json(),
                        binding_fingerprint=fp_m,
                    )
                for i in range(2):
                    await bridge.state.buffer_event(
                        "r_multi_w7",
                        InternalEvent(
                            event_type="x.ev",
                            source_id="s",
                            target_id="t2",
                            data={"msg": "B" * 270_000, "i": i},
                            metadata={"auto_post": False} if i == 1 else {},
                        ).model_dump_json(),
                        binding_fingerprint=fp_m,
                    )
                # Wave 7 P2-03: Dry-run bisection must NOT persist any failed run to history
                hist_before_dry = len(
                    await bridge.state.get_run_history(limit=100, route_id="r_multi_w7")
                )
                res_dry_bis = await bridge.scheduler._flush_buffer(
                    "r_multi_w7", r_multi, TriggerMode.MANUAL, dry_run=True
                )
                assert res_dry_bis.status == "dry_run"
                assert (
                    len(await bridge.state.get_run_history(limit=100, route_id="r_multi_w7"))
                    == hist_before_dry
                )
                # Trigger two disjoint manual batches before the first continuation fires
                await bridge.scheduler._flush_buffer(
                    "r_multi_w7",
                    r_multi,
                    TriggerMode.MANUAL,
                    allowed_targets_override=frozenset({"t1"}),
                )
                await bridge.scheduler._flush_buffer(
                    "r_multi_w7",
                    r_multi,
                    TriggerMode.MANUAL,
                    allowed_targets_override=frozenset({"t2"}),
                )
                for _ in range(200):
                    if (
                        await bridge.state.count_buffered_events("r_multi_w7") == 0
                        and len(sink_m.calls) >= 4
                    ):
                        break
                    await asyncio.sleep(0.05)
                assert await bridge.state.count_buffered_events("r_multi_w7") == 0
                assert len(sink_m.calls) == 4
            finally:
                if orig_tpl_m is not None:
                    bridge.registry.formatters["tpl_1"] = orig_tpl_m
                if orig_wh_m is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_m
            # auto_post=False buffered event is retained on EVENT_DRIVEN flush
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(
                    event_type="x.ev",
                    source_id="s",
                    target_id="t1",
                    metadata={"auto_post": False},
                ).model_dump_json(),
                binding_fingerprint=fp_d,
            )
            await bridge.scheduler._flush_buffer(
                "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.EVENT_DRIVEN
            )
            assert await bridge.state.count_buffered_events("r_digest_ev") == 1
            await bridge.state.clear_buffered_events("r_digest_ev")

            # Wave 7 P2-01: Continuation finding 0 eligible rows still re-arms deferred debounce
            r_ev_deb = bridge.config.routes["r_digest_ev"].model_copy(
                update={"debounce_seconds": 0.05}
            )
            orig_wh_p21 = bridge.registry.sinks.get("webhook.generic")
            sink_p21 = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = sink_p21
            try:
                await bridge.state.buffer_event(
                    "r_p21",
                    InternalEvent(
                        event_type="x.ev", source_id="s", target_id="t1", data={"n": 1}
                    ).model_dump_json(),
                    binding_fingerprint=bridge.scheduler._binding_fingerprint("r_p21", r_ev_deb),
                )
                bridge.scheduler._schedule_continuation(
                    "r_p21",
                    r_ev_deb,
                    TriggerMode.MANUAL,
                    allowed_targets_override=frozenset({"t_none"}),
                    delay_seconds=0.02,
                )
                bridge.scheduler._schedule_debounce("r_p21", r_ev_deb, delay_seconds=0.01)
                for _ in range(100):
                    if (
                        await bridge.state.count_buffered_events("r_p21") == 0
                        and len(sink_p21.calls) >= 1
                    ):
                        break
                    await asyncio.sleep(0.05)
                assert await bridge.state.count_buffered_events("r_p21") == 0
                assert len(sink_p21.calls) == 1
            finally:
                if orig_wh_p21 is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_p21

            # Wave 7 P2-04: Empty-target campaign keeps targetless buffered event; disabled retains
            orig_c1 = bridge.config.campaigns["c1"]
            bridge.config.campaigns["c1"] = orig_c1.model_copy(update={"targets": []})
            try:
                r_notgt = bridge.config.routes["r_digest_ev"].model_copy(
                    update={"targets": [], "poll_targets": []}
                )
                fp_nt = bridge.scheduler._binding_fingerprint("r_notgt", r_notgt)
                await bridge.state.buffer_event(
                    "r_notgt",
                    InternalEvent(
                        event_type="x.ev", source_id="s", target_id=None
                    ).model_dump_json(),
                    binding_fingerprint=fp_nt,
                )
                res_nt = await bridge.scheduler._flush_buffer(
                    "r_notgt", r_notgt, TriggerMode.MANUAL, dry_run=True
                )
                assert res_nt.status == "dry_run" and res_nt.events_filtered == 1
                await bridge.state.clear_buffered_events("r_notgt")
            finally:
                bridge.config.campaigns["c1"] = orig_c1
            bridge.config.campaigns["c1"] = orig_c1.model_copy(update={"enabled": False})
            try:
                await bridge.state.buffer_event(
                    "r_digest_ev",
                    InternalEvent(
                        event_type="x.ev", source_id="s", target_id="t1"
                    ).model_dump_json(),
                    binding_fingerprint=fp_d,
                )
                res_dis_c = await bridge.scheduler._flush_buffer(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.EVENT_DRIVEN
                )
                assert res_dis_c.status == "skipped"
                assert await bridge.state.count_buffered_events("r_digest_ev") == 1
                await bridge.state.clear_buffered_events("r_digest_ev")
            finally:
                bridge.config.campaigns["c1"] = orig_c1

            # Wave 7 P2-05: Non-buffered per_event > 500 raises TemplateBudgetExceededError
            fmt_501 = TemplateFormatter(
                ReportTemplate(
                    template_id="tpl_501",
                    name="T501",
                    campaign_id="c1",
                    batch_mode="per_event",
                    title="T",
                    body="B",
                )
            )
            with pytest.raises(TemplateBudgetExceededError):
                fmt_501.format_batch(
                    [
                        InternalEvent(event_type="x.ev", source_id="s", target_id="t1")
                        for _ in range(501)
                    ]
                )

            # Wave 7 P3-01: Strict top_list rejects >200-char dict key
            from edbridge.core.templates import _apply_filter

            with pytest.raises(TemplateBudgetExceededError):
                _apply_filter({"K" * 201: 10}, "top_list:5", strict=True)

            # Wave 8 P1-R01: 38ed6e4 (v6) fingerprint flushes cleanly on unchanged config
            from edbridge.core.scheduler import compute_v6_route_binding_fingerprint

            v6_fp = compute_v6_route_binding_fingerprint(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                "c1",
                bridge.config.campaigns["c1"],
            )
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(
                    event_type="x.ev", source_id="s", target_id="t1", data={"n": 42}
                ).model_dump_json(),
                binding_fingerprint=v6_fp,
            )
            res_v6 = await bridge.scheduler._flush_buffer(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                TriggerMode.MANUAL,
                dry_run=True,
            )
            assert res_v6.status == "dry_run" and res_v6.events_filtered == 1
            await bridge.state.clear_buffered_events("r_digest_ev")

            # Wave 8 P1-R02: Escaped/truncated malformed JSON warnings never leak raw input
            caplog.clear()
            bad_payloads = [
                r'{\"token\": \"CANARY_ESC\"}',
                r'{"token":"aa\"CANARY_TAIL',
                '{"safe":"' + "X" * 50 + '","token":"' + "v" * 18 + "CANARY_SPLIT",
            ]
            for bp in bad_payloads:
                await bridge.state.buffer_event("r_digest_ev", bp, binding_fingerprint=fp_d)
            with caplog.at_level("WARNING"):
                await bridge.scheduler._flush_buffer(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.MANUAL
                )
            assert "CANARY_ESC" not in caplog.text
            assert "CANARY_TAIL" not in caplog.text
            assert "CANARY_SPLIT" not in caplog.text

            # Wave 8 P1-R03: Base64 padding '=' does not eat following credential key
            assert "CANARY_2" not in _sanitize_error_text(
                "token = Basic dTpwYWE=\napi_key: CANARY_2"
            )
            assert "CANARY_2" not in _sanitize_error_text(
                "token = Basic dTpwYWE= api_key: CANARY_2"
            )

            # Wave 8 P1-R04: Post-send retry readback after sink failure + c2 coalesce
            enq_rb = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(
                            title="c1-rb",
                            description="orig",
                            post_mode="update_or_create",
                            update_key="rb-cross-camp-key",
                        ).model_dump(mode="json"),
                        "status": "pending",
                    }
                ]
            )
            did_rb = enq_rb[0][0]
            assert did_rb is not None
            orig_rb_sink = bridge.registry.sinks.get("webhook.generic")
            orig_get_rb = bridge._get_delivery_outbox_item_best_effort

            class _FailOnceCoalesceSink(EventSink):
                async def send(
                    self,
                    message: OutboundMessage,
                    *,
                    destination_id: str,
                    settings: dict[str, Any],
                    events: list[InternalEvent],
                ) -> DeliveryReceipt:
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error="transient failure",
                        disposition="retry_queued",
                    )

            async def _coalesce_on_readback(did: str, **kw: Any) -> dict[str, Any] | None:
                await bridge.state.enqueue_outbound(
                    [
                        {
                            "route_id": "r_shared",
                            "campaign_id": "c2",
                            "destination_id": "d1",
                            "message": OutboundMessage(
                                title="C2_POST_SEND_SECRET",
                                description="LEAKED_BODY",
                                post_mode="update_or_create",
                                update_key="rb-cross-camp-key",
                            ).model_dump(mode="json"),
                            "events": [
                                InternalEvent(
                                    event_type="x.ev", source_id="s", target_id="t2"
                                ).model_dump(mode="json")
                            ],
                            "status": "pending",
                        }
                    ]
                )
                return await orig_get_rb(did, **kw)

            bridge.registry.sinks["webhook.generic"] = _FailOnceCoalesceSink()
            bridge._get_delivery_outbox_item_best_effort = _coalesce_on_readback  # type: ignore[method-assign]
            try:
                r_rb = await client.post(f"/api/v1/deliveries/{did_rb}/retry", headers=c1_h)
                rb_text = await r_rb.text()
                assert "C2_POST_SEND_SECRET" not in rb_text
                assert "LEAKED_BODY" not in rb_text
            finally:
                bridge._get_delivery_outbox_item_best_effort = orig_get_rb  # type: ignore[method-assign]
                if orig_rb_sink is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_rb_sink

            # Wave 8 P1-R05: Enricher changing target_id t2 -> t1 preserves t2 provenance
            class _RewriteTargetEnricher(ContextProvider):
                async def enrich(self, event: InternalEvent) -> InternalEvent:
                    return event.model_copy(update={"target_id": "t1"})

            bridge.registry.register_provider("rewrite_t1", _RewriteTargetEnricher())
            r_rewr = bridge.config.routes["r_digest_ev"].model_copy(
                update={"targets": ["t1", "t2"], "enrichers": ["rewrite_t1"]}
            )
            orig_wh_r05 = bridge.registry.sinks.get("webhook.generic")
            bridge.registry.sinks["webhook.generic"] = _CountingSink()
            try:
                res_r05 = await bridge.pipeline.execute(
                    "r_digest_ev",
                    r_rewr,
                    [
                        InternalEvent(
                            event_type="x.ev",
                            source_id="s",
                            target_id="t2",
                            data={"secret": "T2_ONLY_DATA"},
                        )
                    ],
                    trigger_mode=TriggerMode.MANUAL,
                )
                assert res_r05.status == "ok"
                hist_r05 = await bridge.state.get_run_history(limit=5, route_id="r_digest_ev")
                row_r05 = next(r for r in hist_r05 if r["run_id"] == res_r05.run_id)
                assert set(json.loads(row_r05["targets_json"])) == {"t1", "t2"}
                r_hist_r05 = await client.get(
                    "/api/v1/history?route_id=r_digest_ev&limit=50", headers=mem_h
                )
                assert all(
                    r["run_id"] != res_r05.run_id
                    for r in (await r_hist_r05.json())["history"]
                )
                did_r05 = res_r05.receipts[0].delivery_id
                r_deliv_r05 = await client.get("/api/v1/deliveries?status=all", headers=mem_h)
                assert all(
                    it["delivery_id"] != did_r05
                    for it in (await r_deliv_r05.json())["deliveries"]
                )
            finally:
                bridge.registry.providers.pop("rewrite_t1", None)
                if orig_wh_r05 is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_r05

            # Wave 8 P1-R06: Legacy 2-key budget dead letter migrated and rejected with 400
            legacy_dl_msg = {
                "title": "Template budget exceeded",
                "description": "Template rendering exceeded maximum output character budget",
            }
            enq_leg_dl = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": legacy_dl_msg,
                        "status": "dead_letter",
                        "attempts": 1,
                        "max_attempts": 1,
                        "error": legacy_dl_msg["description"],
                    }
                ]
            )
            leg_dl_id = enq_leg_dl[0][0]
            assert leg_dl_id is not None
            orig_open_conn = bridge.state._open_connection
            try:
                async def _same_conn() -> Any:
                    return bridge.state._conn

                bridge.state._open_connection = _same_conn  # type: ignore[method-assign]
                await bridge.state.initialize()
            finally:
                bridge.state._open_connection = orig_open_conn  # type: ignore[method-assign]
            leg_dl_sink = _CountingSink()
            orig_wh_leg = bridge.registry.sinks.get("webhook.generic")
            bridge.registry.sinks["webhook.generic"] = leg_dl_sink
            try:
                r_leg_dl = await client.post(
                    f"/api/v1/deliveries/{leg_dl_id}/retry", headers=adm_h
                )
                assert r_leg_dl.status == 400
                assert (await r_leg_dl.json()).get("non_retryable") is True
                assert leg_dl_sink.calls == []
            finally:
                if orig_wh_leg is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_leg

            # Wave 8 P1-R07: AI tools enforce same provenance & target scoping as HTTP
            c1_user_loaded = await bridge.auth.authenticate("c1all", "C1Pass12345!")
            assert c1_user_loaded is not None
            ai_hist = await bridge.ai._execute_tool(
                "list_run_history",
                {"limit": 50},
                user_role=Role.MEMBER,
                username=c1_user_loaded.username,
                user=c1_user_loaded,
            )
            ai_run_ids = {r["run_id"] for r in ai_hist["runs"]}
            assert "run-c1-t2" not in ai_run_ids
            assert "run-null-camp" not in ai_run_ids
            assert "run-c1-legacy-null-targets" not in ai_run_ids
            ai_deliv = await bridge.ai._execute_tool(
                "list_deliveries",
                {"status": "all", "limit": 50},
                user_role=Role.MEMBER,
                username=c1_user_loaded.username,
                user=c1_user_loaded,
            )
            ai_dids = {d["delivery_id"] for d in ai_deliv["deliveries"]}
            assert did_sh not in ai_dids
            assert did_t2 not in ai_dids

            # Wave 8 P2-R01: Unrestricted member HTTP trigger accepts targetless buffered event
            orig_c1_p2 = bridge.config.campaigns["c1"]
            orig_r_p2 = bridge.config.routes["r_digest_ev"]
            unrest_mem = await bridge.auth.create_user(
                "unrest_c1", "UnrestPass123!", role=Role.MEMBER
            )
            await bridge.auth.set_campaign_membership(
                unrest_mem.user_id,
                "c1",
                permissions=[
                    CampaignPermission.CAMPAIGN_VIEW.value,
                    CampaignPermission.CARD_SEND.value,
                ],
                allowed_targets=None,
                allowed_destinations=["d1"],
            )
            unrest_tok = await bridge.auth.create_session(unrest_mem.user_id)
            unrest_h = {"Cookie": f"edbridge_session={unrest_tok}"}
            bridge.config.campaigns["c1"] = orig_c1_p2.model_copy(update={"targets": []})
            empty_r = orig_r_p2.model_copy(update={"targets": [], "poll_targets": []})
            bridge.config.routes["r_digest_ev"] = empty_r
            bridge.scheduler._routes["r_digest_ev"] = empty_r
            orig_wh_p2r1 = bridge.registry.sinks.get("webhook.generic")
            sink_p2r1 = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = sink_p2r1
            try:
                fp_empty = bridge.scheduler._binding_fingerprint("r_digest_ev", empty_r)
                await bridge.state.buffer_event(
                    "r_digest_ev",
                    InternalEvent(
                        event_type="x.ev",
                        source_id="s",
                        target_id=None,
                        metadata={"auto_post": False},
                    ).model_dump_json(),
                    binding_fingerprint=fp_empty,
                )
                r_p2r1 = await client.post(
                    "/api/v1/routes/r_digest_ev/trigger",
                    headers=unrest_h,
                    json={"dry_run": False},
                )
                assert r_p2r1.status == 200
                assert (await r_p2r1.json()).get("status") == "ok"
                assert len(sink_p2r1.calls) == 1
            finally:
                bridge.config.campaigns["c1"] = orig_c1_p2
                bridge.config.routes["r_digest_ev"] = orig_r_p2
                bridge.scheduler._routes["r_digest_ev"] = orig_r_p2
                if orig_wh_p2r1 is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_p2r1

            # Wave 8 P2-R02: 505 newer inaccessible t2 runs do not starve visible t1 run
            await bridge.state.record_run(
                run_id="run-starve-visible-t1",
                route_id="r_digest_ev",
                campaign_id="c1",
                targets=["t1"],
                trigger_mode=TriggerMode.MANUAL.value,
                status="ok",
                events_in=1,
                messages_out=1,
                duration_ms=1.0,
                created_at="2029-01-01T00:00:00+00:00",
            )
            for idx_s in range(505):
                await bridge.state.record_run(
                    run_id=f"run-starve-t2-{idx_s}",
                    route_id="r_digest_ev",
                    campaign_id="c1",
                    targets=["t2"],
                    trigger_mode=TriggerMode.MANUAL.value,
                    status="ok",
                    events_in=1,
                    messages_out=1,
                    duration_ms=1.0,
                    created_at=f"2029-01-02T00:{idx_s // 60:02d}:{idx_s % 60:02d}+00:00",
                )
            r_starve = await client.get(
                "/api/v1/history?route_id=r_digest_ev&limit=1", headers=mem_h
            )
            assert r_starve.status == 200
            starve_hist = (await r_starve.json())["history"]
            assert len(starve_hist) == 1
            assert starve_hist[0]["run_id"] == "run-starve-visible-t1"

            # Wave 8 P2-R03: Dismiss + purge between retry auth and claim returns HTTP 409
            enq_purge = await bridge.state.enqueue_outbound(
                [
                    {
                        "route_id": "r_digest_ev",
                        "campaign_id": "c1",
                        "destination_id": "d1",
                        "message": OutboundMessage(title="prg", description="x").model_dump(
                            mode="json"
                        ),
                        "status": "pending",
                    }
                ]
            )
            did_prg = enq_purge[0][0]
            assert did_prg is not None
            orig_retry_prg = bridge.retry_delivery_now

            async def _dismiss_and_purge_then_retry(did: str, **kw: Any) -> dict[str, Any]:
                await bridge.state.dismiss_delivery(did)
                await bridge.state.enqueue_outbound(
                    [
                        {
                            "route_id": "r_digest_ev",
                            "campaign_id": "c1",
                            "destination_id": "d1",
                            "message": OutboundMessage(title=f"f{i}", description="x").model_dump(
                                mode="json"
                            ),
                            "status": "delivered",
                        }
                        for i in range(105)
                    ]
                )
                await bridge.state.purge_finished_deliveries(keep_recent=100)
                return await orig_retry_prg(did, **kw)

            bridge.retry_delivery_now = _dismiss_and_purge_then_retry  # type: ignore[method-assign]
            try:
                r_prg = await client.post(
                    f"/api/v1/deliveries/{did_prg}/retry", headers=adm_h
                )
                assert r_prg.status == 409
            finally:
                bridge.retry_delivery_now = orig_retry_prg  # type: ignore[method-assign]

            # Wave 9/10: Multiline & padded Token/Bearer/Basic redaction cases
            for sample in (
                "token:\n  CANARY_1",
                'api_key:\r\n    "CANARY_1"',
                "Bearer\n CANARY_1",
                "Authorization: Bearer\n  CANARY_1",
                "token = Bearer\n   CANARY_1",
                'auth failed: {\n"token":\n"CANARY_1"\n}',
                "Authorization: Token key = CANARY_1==",
                "Authorization: Token key = YWJjMTI=",
                "Authorization: Token token = CANARY_PAD==",
                "Authorization: Token key = abc== api_key: CANARY_1",
                "Authorization: Token foo: CANARY_1",
                "Authorization: Token token: CANARY_1",
                "token=Token foo = CANARY_1",
                "token = Token token = CANARY_1",
                "token=Bearer api_key: CANARY_1",
                "token = Basic dTpwYWE=\napi_key: CANARY_2",
                "token = Basic dTpwYWE= api_key: CANARY_2",
                "Authorization: Basic dTpwYWE=\napi_key: CANARY_1",
                "Authorization: Bearer secretToken= api_key: VAL",
                "Authorization: Basic ABtoken= api_key: VAL",
                "Authorization: Bearer secretToken== api_key: VAL",
                "token=Bearer api_key= VAL",
                "Authorization: Basic api_key= VAL",
                "token=Bearer api_key= YWJjMTI=",
                "Authorization: Bearer secretToken= api_key= VAL",
                "Authorization: Bearer secretToken= api_key:\n  VAL",
                "Authorization: Bearer secretToken= api_key=\r\n  VAL",
                "Authorization: Bearer secretToken= done",
                "Authorization: Basic ABtoken= done",
                "Authorization: Basic api_key=\r\n  VAL",
                "Authorization: Bearer secretToken=\n  api_key: VAL",
                "token=Bearer api_key= Bearer CANARY",
                "token=Bearer api_key= Basic CANARY",
                "token=Bearer api_key= Token CANARY",
                'token=Bearer api_key= Token "CANARY"',
                "token=Bearer api_key= Token foo = CANARY",
                "Authorization: Basic api_key= Bearer CANARY",
                "Authorization: Bearer secretToken= api_key= Bearer CANARY",
                "token=Bearer api_key= Bearer\n  CANARY",
            ):
                cleaned_s = _sanitize_error_text(sample)
                for banned in (
                    "CANARY",
                    "YWJjMTI",
                    "abc==",
                    "dTpwYWE=",
                    "secretToken=",
                    "ABtoken=",
                    "VAL",
                ):
                    assert banned not in cleaned_s, f"'{banned}' remained in: {cleaned_s!r}"
            done_kept = _sanitize_error_text("token=Bearer api_key= YWJjMTI= done")
            assert "YWJjMTI" not in done_kept and "done" in done_kept
            host_kept = _sanitize_error_text(
                "Authorization: Bearer secretToken= host=example.com"
            )
            assert "secretToken=" not in host_kept and "host=example.com" in host_kept
            # Wave 14 (P2-01): Nested padded/quoted Token credentials preserve suffixes
            for sample, expected_suffix in (
                ("token=Bearer api_key= Token YWJjMTI= done", "done"),
                ("token=Bearer api_key= Token YWJjMTI= host=example.com", "host=example.com"),
                ('token=Bearer api_key= Token "YWJjMTI=" done', "done"),
                ("token=Bearer api_key= Token 'YWJjMTI=' done", "done"),
                (r'token=Bearer api_key= Token \"YWJjMTI=\" done', "done"),
                ("token=Bearer api_key= Token YWJjMTI== done", "done"),
                ("Authorization: Token YWJjMTI= done", "done"),
                ('Authorization: Token "YWJjMTI=" done', "done"),
                ('Token "foo"= "CANARY_QV" done', "done"),
                ('Token "foo"= CANARY_QV done', "done"),
                ("Token 'foo'= 'CANARY_QV' done", "done"),
                (r'Token \"foo\"= \"CANARY_QV\" done', "done"),
                ('Authorization: Token "foo"= "CANARY_QV" done', "done"),
                ('token=Bearer api_key= Token "foo"= "CANARY_QV" done', "done"),
            ):
                cleaned_p = _sanitize_error_text(sample)
                assert "YWJjMTI" not in cleaned_p and "CANARY_QV" not in cleaned_p, (
                    f"secret leaked in: {cleaned_p!r}"
                )
                assert expected_suffix in cleaned_p, (
                    f"'{expected_suffix}' lost in: {cleaned_p!r}"
                )
            for sample in (
                'Token "token"= "CANARY"',
                'Authorization: Token "token"= "CANARY_Q"',
                'Token "foo"= api_key: VAL',
                'Token "foo"= Bearer CANARY',
                "Token YWJjMTI=\napi_key: VAL",
                "Token YWJjMTI= api_key: VAL",
                "token=Bearer api_key= Token YWJjMTI= api_key: VAL",
                "token=Bearer api_key= Token api_key= VAL",
                "Authorization: Token api_key= Bearer CANARY",
            ):
                cleaned_q = _sanitize_error_text(sample)
                for banned in ("CANARY", "YWJjMTI", "VAL"):
                    assert banned not in cleaned_q, f"'{banned}' leaked in: {cleaned_q!r}"

            # Wave 10 P2-01: Exact registered target IDs preserved without stripping
            from edbridge.core.pipeline import _event_provenance_targets

            assert _event_provenance_targets(
                InternalEvent(event_type="x.ev", source_id="s", target_id="zone ")
            ) == ["zone "]
            assert _event_provenance_targets(
                InternalEvent(
                    event_type="x.ev",
                    source_id="s",
                    target_id="zone",
                    metadata={"_provenance_targets": ["zone", "zone "]},
                )
            ) == ["zone", "zone "]

            # Wave 9: Enricher chain returning fresh InternalEvent keeps prior target provenance
            class _AddT2Enricher(ContextProvider):
                async def enrich(self, event: InternalEvent) -> InternalEvent:
                    out = event.model_copy(deep=True)
                    out.data["contribution"] = "T2_PRIVATE_CHAIN"
                    out.target_id = "t2"
                    return out

            class _FreshT1Enricher(ContextProvider):
                async def enrich(self, event: InternalEvent) -> InternalEvent:
                    return InternalEvent(
                        event_type=event.event_type,
                        source_id=event.source_id,
                        target_id="t1",
                        data=dict(event.data),
                    )

            bridge.registry.register_provider("w9_add_t2", _AddT2Enricher())
            bridge.registry.register_provider("w9_fresh_t1", _FreshT1Enricher())
            r_w9_chain = bridge.config.routes["r_digest_ev"].model_copy(
                update={"targets": ["t1", "t2"], "enrichers": ["w9_add_t2", "w9_fresh_t1"]}
            )
            orig_wh_w9 = bridge.registry.sinks.get("webhook.generic")
            bridge.registry.sinks["webhook.generic"] = _CountingSink()
            try:
                res_w9 = await bridge.pipeline.execute(
                    "r_digest_ev",
                    r_w9_chain,
                    [InternalEvent(event_type="x.ev", source_id="s", target_id="t1")],
                    trigger_mode=TriggerMode.MANUAL,
                )
                assert res_w9.status == "ok"
                hist_w9 = await bridge.state.get_run_history_filtered(
                    limit=1,
                    route_id="r_digest_ev",
                    predicate=lambda r: r["run_id"] == res_w9.run_id,
                )
                assert len(hist_w9) == 1
                row_w9 = hist_w9[0]
                assert set(json.loads(row_w9["targets_json"])) == {"t1", "t2"}
                did_w9 = res_w9.receipts[0].delivery_id
                assert did_w9 is not None
                it_w9 = await bridge.state.get_delivery_outbox_item(did_w9)
                assert it_w9 is not None
                assert "t2" in it_w9["events"][0]["metadata"].get("_provenance_targets", [])
                r_w9_h = await client.get(
                    "/api/v1/history?route_id=r_digest_ev&limit=50", headers=mem_h
                )
                assert all(
                    r["run_id"] != res_w9.run_id for r in (await r_w9_h.json())["history"]
                )
                r_w9_d = await client.get("/api/v1/deliveries?status=all", headers=mem_h)
                assert all(
                    it["delivery_id"] != did_w9
                    for it in (await r_w9_d.json())["deliveries"]
                )
                r_w9_ret = await client.post(
                    f"/api/v1/deliveries/{did_w9}/retry", headers=c1_h
                )
                assert r_w9_ret.status == 403
                # Positive control: c1_h (with CARD_SEND) can view & retry a t1-only delivery
                res_w9_ctrl = await bridge.pipeline.execute(
                    "r_digest_ev",
                    bridge.config.routes["r_digest_ev"],
                    [InternalEvent(event_type="x.ev", source_id="s", target_id="t1")],
                    trigger_mode=TriggerMode.MANUAL,
                )
                did_w9_ctrl = res_w9_ctrl.receipts[0].delivery_id
                assert did_w9_ctrl is not None
                r_w9_ctrl_d = await client.get("/api/v1/deliveries?status=all", headers=c1_h)
                assert any(
                    it["delivery_id"] == did_w9_ctrl
                    for it in (await r_w9_ctrl_d.json())["deliveries"]
                )
                r_w9_ctrl_ret = await client.post(
                    f"/api/v1/deliveries/{did_w9_ctrl}/retry", headers=c1_h
                )
                assert r_w9_ctrl_ret.status == 200
                # AI listing tools also exclude enricher-chain run & delivery IDs
                ai_w9_h = await bridge.ai._execute_tool(
                    "list_run_history",
                    {"limit": 50, "route_id": "r_digest_ev"},
                    user_role=Role.MEMBER,
                    username=c1_user_loaded.username,
                    user=c1_user_loaded,
                )
                assert all(r["run_id"] != res_w9.run_id for r in ai_w9_h["runs"])
                ai_w9_d = await bridge.ai._execute_tool(
                    "list_deliveries",
                    {"status": "all", "limit": 50},
                    user_role=Role.MEMBER,
                    username=c1_user_loaded.username,
                    user=c1_user_loaded,
                )
                assert all(d["delivery_id"] != did_w9 for d in ai_w9_d["deliveries"])
            finally:
                bridge.registry.providers.pop("w9_add_t2", None)
                bridge.registry.providers.pop("w9_fresh_t1", None)
                if orig_wh_w9 is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_w9

            # Wave 9: Pre-existing _provenance_targets preserved on formatter error
            class _ErrBudgetFmt(MessageFormatter):
                def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
                    raise TemplateBudgetExceededError(f"Budget hit on {event.data['label']}")

                def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
                    return self.format_event(events[0])

            orig_fmt_w9 = bridge.registry.formatters.get("tpl_1")
            bridge.registry.formatters["tpl_1"] = _ErrBudgetFmt()
            try:
                res_w9_pre = await bridge.pipeline.execute(
                    "r_digest_ev",
                    bridge.config.routes["r_digest_ev"],
                    [
                        InternalEvent(
                            event_type="x.ev",
                            source_id="s",
                            target_id="t1",
                            data={"label": "T2_PREPROV"},
                            metadata={"_provenance_targets": ["t1", "t2"]},
                        )
                    ],
                    trigger_mode=TriggerMode.MANUAL,
                )
                assert res_w9_pre.status == "error"
                hist_w9_pre = await bridge.state.get_run_history_filtered(
                    limit=1,
                    route_id="r_digest_ev",
                    predicate=lambda r: r["run_id"] == res_w9_pre.run_id,
                )
                assert len(hist_w9_pre) == 1
                row_w9_pre = hist_w9_pre[0]
                assert set(json.loads(row_w9_pre["targets_json"])) == {"t1", "t2"}
                r_w9_pre = await client.get(
                    "/api/v1/history?route_id=r_digest_ev&limit=50", headers=mem_h
                )
                assert all(
                    r["run_id"] != res_w9_pre.run_id
                    for r in (await r_w9_pre.json())["history"]
                )
                ai_w9_pre = await bridge.ai._execute_tool(
                    "list_run_history",
                    {"limit": 50, "route_id": "r_digest_ev"},
                    user_role=Role.MEMBER,
                    username=c1_user_loaded.username,
                    user=c1_user_loaded,
                )
                assert all(r["run_id"] != res_w9_pre.run_id for r in ai_w9_pre["runs"])
            finally:
                if orig_fmt_w9 is not None:
                    bridge.registry.formatters["tpl_1"] = orig_fmt_w9

            # P1-15: Removing unrelated camp target t2 preserves r_digest_ev (targets=[t1]) fp
            from edbridge.core.scheduler import compute_route_binding_fingerprint

            fp_with_t2 = compute_route_binding_fingerprint(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                "c1",
                bridge.config.campaigns["c1"],
            )
            c1_no_t2 = bridge.config.campaigns["c1"].model_copy(update={"targets": ["t1"]})
            fp_without_t2 = compute_route_binding_fingerprint(
                "r_digest_ev", bridge.config.routes["r_digest_ev"], "c1", c1_no_t2
            )
            assert fp_with_t2 == fp_without_t2

            # P2-10: Chunked delete_buffered_event_ids handles >1000 IDs safely
            many_ids = [
                await bridge.state.buffer_event(
                    "r_chunk_del",
                    "{}",
                    binding_fingerprint="chunk",
                )
                for _ in range(1050)
            ]
            assert await bridge.state.delete_buffered_event_ids("r_chunk_del", many_ids) == 1050
            assert await bridge.state.count_buffered_events("r_chunk_del") == 0

            # Wave 6: Empty manual snapshot returns skipped without adopting later rows
            await bridge.state.clear_buffered_events("r_digest_ev")
            res_empty_snap = await bridge.scheduler._flush_buffer(
                "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.MANUAL
            )
            assert res_empty_snap.status == "skipped"

            # Wave 6: Legacy Wave-4 fingerprint accepted for unchanged route on upgrade
            from edbridge.core.scheduler import compute_legacy_route_binding_fingerprint

            legacy_fp = compute_legacy_route_binding_fingerprint(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                "c1",
                bridge.config.campaigns["c1"],
            )
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint=legacy_fp,
            )
            res_legacy = await bridge.scheduler._flush_buffer(
                "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.MANUAL, dry_run=True
            )
            assert res_legacy.status == "dry_run" and res_legacy.events_filtered == 1
            await bridge.state.clear_buffered_events("r_digest_ev")

            # Wave 6: Single oversized head event is dead-lettered and remaining valid event drains
            orig_tpl_fmt_w6 = bridge.registry.formatters.get("tpl_1")
            bridge.registry.formatters["tpl_1"] = TemplateFormatter(
                ReportTemplate(
                    template_id="tpl_1",
                    name="T1",
                    campaign_id="c1",
                    batch_mode="per_event",
                    title="T1",
                    body="{{data.msg}}",
                )
            )
            orig_wh_w6 = bridge.registry.sinks.get("webhook.generic")
            sink_w6 = _CountingSink()
            bridge.registry.sinks["webhook.generic"] = sink_w6
            try:
                await bridge.state.buffer_event(
                    "r_digest_ev",
                    InternalEvent(
                        event_type="x.ev",
                        source_id="s",
                        target_id="t1",
                        data={"msg": "O" * 530_000},
                    ).model_dump_json(),
                    binding_fingerprint=fp_d,
                )
                await bridge.state.buffer_event(
                    "r_digest_ev",
                    InternalEvent(
                        event_type="x.ev",
                        source_id="s",
                        target_id="t1",
                        data={"msg": "VALID_AFTER_OVERSIZED"},
                    ).model_dump_json(),
                    binding_fingerprint=fp_d,
                )
                res_head_dl = await bridge.scheduler._flush_buffer(
                    "r_digest_ev", bridge.config.routes["r_digest_ev"], TriggerMode.MANUAL
                )
                assert res_head_dl.budget_exceeded is True and res_head_dl.outbox_recorded is True
                for _ in range(100):
                    if (
                        await bridge.state.count_buffered_events("r_digest_ev") == 0
                        and len(sink_w6.calls) >= 1
                    ):
                        break
                    await asyncio.sleep(0.05)
                assert await bridge.state.count_buffered_events("r_digest_ev") == 0
                assert any("VALID_AFTER_OVERSIZED" in m.description for m in sink_w6.calls)
            finally:
                if orig_tpl_fmt_w6 is not None:
                    bridge.registry.formatters["tpl_1"] = orig_tpl_fmt_w6
                if orig_wh_w6 is not None:
                    bridge.registry.sinks["webhook.generic"] = orig_wh_w6

            # P1-15: clear_buffered_events with exclude_fingerprint preserves newly buffered rows
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint="old-fp",
            )
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint=fp_d,
            )
            await bridge.state.clear_buffered_events("r_digest_ev", exclude_fingerprint=fp_d)
            assert await bridge.state.count_buffered_events("r_digest_ev") == 1
            await bridge.state.clear_buffered_events("r_digest_ev")

            # P1-16 & A2: Transient filter exception retains buffered event AND redacts log secrets
            class _BoomFilter(EventFilter):
                def matches(
                    self, event: InternalEvent, config: dict[str, Any] | None = None
                ) -> bool:
                    raise RuntimeError("token = CANARY_LOG_SECRET")

            bridge.registry.register_filter("boom_filter", _BoomFilter())
            boom_route = bridge.config.routes["r_digest_ev"].model_copy(
                update={"custom_filters": ["boom_filter"]}
            )
            fp_boom = bridge.scheduler._binding_fingerprint("r_digest_ev", boom_route)
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint=fp_boom,
            )
            with caplog.at_level("WARNING"):
                res_boom = await bridge.scheduler._flush_buffer(
                    "r_digest_ev", boom_route, TriggerMode.MANUAL, dry_run=False
                )
            assert res_boom.status == "error"
            assert "CANARY_LOG_SECRET" not in caplog.text
            assert await bridge.state.count_buffered_events("r_digest_ev") == 1
            await bridge.state.clear_buffered_events("r_digest_ev")

            # P1-17: uninstall_pack restores staged files if reload fails after staging
            fake_pack_dir = bridge._resolved_packs_dir() / "dummy_stage_pack"
            fake_pack_dir.mkdir(parents=True, exist_ok=True)
            marker = fake_pack_dir / "marker.txt"
            marker.write_text("keep-me", encoding="utf-8")
            from edbridge.core.packs import LoadedPack, PackManifest, PackMetadata

            bridge.packs.register(
                LoadedPack(
                    manifest=PackManifest(
                        pack=PackMetadata(
                            pack_id="dummy_stage_pack", name="Dummy", version="1.0.0"
                        ),
                        api_version="1.0",
                    ),
                    root_dir=fake_pack_dir,
                    source="directory",
                )
            )
            orig_reload_unlk = bridge._reload_unlocked

            async def _fail_unlk(*a: Any, **k: Any) -> None:
                if not k.get("_rollback_pass"):
                    raise RuntimeError("boom reload")

            bridge._reload_unlocked = _fail_unlk  # type: ignore[method-assign]
            try:
                with pytest.raises(RuntimeError, match="boom reload"):
                    await bridge.uninstall_pack("dummy_stage_pack")
                assert marker.exists() and marker.read_text(encoding="utf-8") == "keep-me"
            finally:
                bridge._reload_unlocked = orig_reload_unlk  # type: ignore[method-assign]
                bridge.packs.packs.pop("dummy_stage_pack", None)
                bridge._runtime_degraded = False
                bridge._runtime_ready.set()

            # Wave 7 P1-09: Failed restore move during uninstall_pack preserves staging dir
            fake_pack_dir2 = bridge._resolved_packs_dir() / "dummy_keep_stage"
            fake_pack_dir2.mkdir(parents=True, exist_ok=True)
            marker2 = fake_pack_dir2 / "marker.txt"
            marker2.write_text("only-copy", encoding="utf-8")
            bridge.packs.register(
                LoadedPack(
                    manifest=PackManifest(
                        pack=PackMetadata(
                            pack_id="dummy_keep_stage", name="Dummy2", version="1.0.0"
                        ),
                        api_version="1.0",
                    ),
                    root_dir=fake_pack_dir2,
                    source="directory",
                )
            )
            orig_shutil_move = shutil.move
            move_calls = 0

            def _fail_restore_move(src: Any, dst: Any, *a: Any, **k: Any) -> Any:
                nonlocal move_calls
                move_calls += 1
                if move_calls >= 2:
                    raise OSError("restore move failed")
                return orig_shutil_move(src, dst, *a, **k)

            bridge._reload_unlocked = _fail_unlk  # type: ignore[method-assign]
            try:
                with (
                    pytest.MonkeyPatch.context() as mp,
                    pytest.raises(RuntimeError, match="boom reload"),
                ):
                    mp.setattr(shutil, "move", _fail_restore_move)
                    await bridge.uninstall_pack("dummy_keep_stage")
                stage_parent = bridge._resolved_packs_dir() / ".uninstall_tmp"
                preserved = list(stage_parent.rglob("marker.txt")) if stage_parent.exists() else []
                assert len(preserved) == 1
                assert preserved[0].read_text(encoding="utf-8") == "only-copy"
            finally:
                bridge._reload_unlocked = orig_reload_unlk  # type: ignore[method-assign]
                bridge.packs.packs.pop("dummy_keep_stage", None)
                bridge._runtime_degraded = False
                bridge._runtime_ready.set()
                shutil.rmtree(bridge._resolved_packs_dir() / ".uninstall_tmp", ignore_errors=True)

            # P1-08 & P1-17: Drain raises TimeoutError with active reader & cancellation keeps ready
            async with bridge.acquire_runtime_generation():
                with pytest.raises(TimeoutError):
                    await bridge._drain_generation_readers(timeout=0.05)
                assert bridge._runtime_ready.is_set() is True
                assert bridge._runtime_degraded is False

            # P1-04: Buffered row with stale binding_fingerprint is dropped before flush
            from edbridge.core.scheduler import compute_route_binding_fingerprint

            fp_before = compute_route_binding_fingerprint(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                "c1",
                bridge.config.campaigns["c1"],
            )
            assert fp_before
            await bridge.state.buffer_event(
                "r_digest_ev",
                InternalEvent(event_type="x.ev", source_id="s", target_id="t1").model_dump_json(),
                binding_fingerprint="stale-fingerprint-mismatch",
            )
            res_stale_fp = await bridge.scheduler._flush_buffer(
                "r_digest_ev",
                bridge.config.routes["r_digest_ev"],
                TriggerMode.MANUAL,
                dry_run=False,
            )
            assert res_stale_fp.status == "skipped"
            assert await bridge.state.count_buffered_events("r_digest_ev") == 0

            # P2-01: Scoped get_sources_overview does not fall back to global data_source_status
            class _LeakyPlugin:
                def get_manifest(self) -> Any:
                    from edbridge.core.manifest import PluginManifest

                    return PluginManifest(plugin_id="leaky_test", name="Leaky", version="1.0.0")

                def data_source_status(self) -> dict[str, Any]:
                    raise AssertionError("global data_source_status must not be called when scoped")

            bridge.registry.plugins["leaky_test"] = _LeakyPlugin()  # type: ignore[assignment]
            bridge.targets.register(
                Target(target_id="t_leaky", plugin="leaky_test.src", enabled=False)
            )
            try:
                scoped_overview = bridge.get_sources_overview(allowed_targets={"t_leaky"})
                leaky_entry = next(
                    (
                        p
                        for p in scoped_overview.get("plugins", [])
                        if p.get("plugin_id") == "leaky_test"
                    ),
                    None,
                )
                assert leaky_entry is not None
                assert leaky_entry.get("mode") == "scoped"
                assert leaky_entry.get("ready") is False
            finally:
                bridge.registry.plugins.pop("leaky_test", None)
                bridge.targets.unregister("t_leaky")

            # P2-02: Deleting template referenced by another campaign's route is blocked (403)
            # r_shared uses tpl_1 and belongs to c2 as well as c1 (c2 lacks ROUTE_MANAGE/CARD_EDIT)
            r_del_tpl = await client.delete("/api/v1/templates/tpl_1", headers=mem_h)
            assert r_del_tpl.status == 403

            # P1-07: Real reload + rollback failure converges cleanly to 503 (never hangs)
            orig_reload = bridge.reload

            async def _boom_reload(_new_cfg: Any) -> None:
                raise RuntimeError("simulated reload + rollback failure")

            bridge.reload = _boom_reload  # type: ignore[method-assign]
            try:
                r_fail = await client.put(
                    "/api/v1/campaigns/c1",
                    headers=adm_h,
                    json={
                        "name": "Trigger Fail",
                        "targets": ["t1", "t2"],
                        "destinations": ["d1", "d2"],
                        "destination_groups": ["grp_split"],
                        "routes": ["r_digest_ev", "r_shared", "r_dangling_ref"],
                        "templates": ["tpl_1", "tpl_dangling"],
                        "enrichers": [],
                    },
                )
                assert r_fail.status == 400
                assert bridge._runtime_degraded is True
                assert bridge._runtime_ready.is_set()
                r_deg = await client.get("/api/v1/routes", headers=adm_h)
                assert r_deg.status == 503
                r_prev_deg = await client.post(
                    "/api/v1/templates/preview",
                    headers=adm_h,
                    json={"template": {"title": "T", "body": "B"}, "events": []},
                )
                assert r_prev_deg.status == 503
            finally:
                bridge.reload = orig_reload  # type: ignore[method-assign]
                bridge._runtime_degraded = False
                bridge._runtime_ready.set()
    finally:
        await bridge.shutdown()
