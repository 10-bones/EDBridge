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
from edbridge.core.interfaces import ContextProvider, EventFilter, EventSink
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

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        event.context["enriched_note"] = f"checked:{event.data.get('name', 'unknown')}"
        return event


class _FailingEnricher(ContextProvider):
    name = "failing_enricher"

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        raise RuntimeError(
            "upstream failed at https://user:secret@example.com/webhooks/12345/supersecrettoken?api_key=abc"
        )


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
    targets.register(Target(target_id="t_dev", plugin="manual", tags=["dev"]))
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
        assert by_name["custom_filter:score_min"]["passed"] is False
        assert by_name["custom_filter:nonexistent_filter"]["passed"] is True
        assert by_name["client_options"]["passed"] is False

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


async def test_http_simulate_route_saved_draft_validation_and_rbac(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db")),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
        plugins={"webhook": PluginEntryConfig(enabled=True)},
        targets={
            "t1": TargetEntryConfig(plugin="manual"),
            "t2": TargetEntryConfig(plugin="manual"),
        },
        destinations={
            "d1": DestinationEntryConfig(
                plugin="webhook.generic", settings={"url": "https://example.invalid/hook1"}
            ),
            "d2": DestinationEntryConfig(
                plugin="webhook.generic", settings={"url": "https://example.invalid/hook2"}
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
                routes=["r_plain", "r_enriched"],
            )
        },
        templates={
            "tpl_1": {
                "template_id": "tpl_1",
                "title": "Event: {{data.msg}}",
                "body": "From {{target_id}}",
            }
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
        },
    )

    bridge = BridgeApp(cfg, plugins=get_builtin_plugins(), config_path=cfg_path)
    bridge.registry.register_provider("ok_enricher", _OkEnricher())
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
    admin_tok = await bridge.auth.create_session(admin_user.user_id)
    viewer_tok = await bridge.auth.create_session(viewer_user.user_id)
    operator_tok = await bridge.auth.create_session(operator_user.user_id)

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

            # Viewer cannot simulate saved route that runs enrichers
            r_v_enrich = await client.post(
                "/api/v1/routes/simulate",
                headers=viewer_h,
                json={"route_id": "r_enriched", "events": [sample_event]},
            )
            assert r_v_enrich.status == 403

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

            # Operator blocked from draft referencing inaccessible dest d2 via group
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
