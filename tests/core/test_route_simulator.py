"""Tests for the side-effect-free Route Dry-Run & Event Replay Simulator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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

        # Manual trigger + apply_filters=False bypasses filters and client auto_post
        diag_manual = pipe.diagnose_match(
            route, bad_ev, trigger_mode=TriggerMode.MANUAL, apply_filters=False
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
        "camp_ops": CampaignConfig(name="Ops Center", enabled=True, routes=["r1"]),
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
        assert d1["planned_messages"][0]["coalesced_in_batch"] is False
        assert d1["planned_messages"][1]["coalesced_in_batch"] is True
    finally:
        await state.close()


def test_markup_link_placeholder_no_attribute_breakout() -> None:
    from edbridge.core.markup import render_html

    rendered = render_html("[click](https://example.com/||spoiler||)")
    assert '<a href="https://example.com/||spoiler||"' in rendered
    assert 'target="_blank"' in rendered
    assert 'rel="noopener noreferrer"' in rendered
    assert "<span" not in rendered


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
            "g_secret": DestinationGroupConfig(name="Secret", destinations=["d2"])
        },
        campaigns={
            "c1": CampaignConfig(
                name="Alpha",
                targets=["t1", "t2"],
                destinations=["d1", "d2"],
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
                routes=["r_shared"],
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
        },
    )

    bridge = BridgeApp(cfg, plugins=get_builtin_plugins(), config_path=cfg_path)
    live_enr = _LiveNetworkEnricher()
    bridge.registry.register_provider("ok_enricher", _OkEnricher())
    bridge.registry.register_provider("live_enricher", live_enr)
    bridge.registry.register_provider("disallowed_enricher", _LiveNetworkEnricher())
    await bridge.startup(start_sources=False)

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

            # /api/v1/schemas hides inaccessible templates and destination_instance_formats
            r_schemas_v = await client.get("/api/v1/schemas", headers=viewer_h)
            assert r_schemas_v.status == 200
            schemas_v = await r_schemas_v.json()
            assert "tpl_1" in schemas_v["formatters"]
            assert "tpl_c2" not in schemas_v["formatters"]
            assert "d2" not in schemas_v["destination_instance_formats"]
            assert "d3" not in schemas_v["destination_instance_formats"]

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

            # /api/v1/events/enrich blocks unauthorized target_id for non-admin
            r_ev_enrich_bad_t = await client.post(
                "/api/v1/events/enrich",
                headers=enricher_h,
                json={
                    "event": {**sample_event, "target_id": "t2"},
                    "enrichers": ["ok_enricher"],
                },
            )
            assert r_ev_enrich_bad_t.status == 403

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
