"""Tests for filtered Delivery Outbox & Run History observability APIs."""

from __future__ import annotations

from pathlib import Path

import yaml
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import CampaignPermission, Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    DestinationEntryConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.events import InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.templates import ReportTemplate
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins


async def test_deliveries_and_history_filters_non_retryable_and_rbac(tmp_path: Path) -> None:
    cfg_path = tmp_path / "obs_config.yaml"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "obs.db")),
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
        campaigns={
            "c1": CampaignConfig(
                name="Campaign 1",
                targets=["t1"],
                destinations=["d1"],
                routes=["r1"],
                templates=["tpl1"],
            ),
            "c2": CampaignConfig(
                name="Campaign 2",
                targets=["t2"],
                destinations=["d2"],
                routes=["r2"],
                templates=["tpl2"],
            ),
        },
        templates={
            "tpl1": ReportTemplate(
                template_id="tpl1", name="T1", campaign_id="c1", title="T1", body="ok"
            ).model_dump(mode="json"),
            "tpl2": ReportTemplate(
                template_id="tpl2", name="T2", campaign_id="c2", title="T2", body="ok"
            ).model_dump(mode="json"),
        },
        routes={
            "r1": RouteEntryConfig(
                mode="event_driven",
                campaign_id="c1",
                targets=["t1"],
                formatter="tpl1",
                destinations=["d1"],
            ),
            "r2": RouteEntryConfig(
                mode="event_driven",
                campaign_id="c2",
                targets=["t2"],
                formatter="tpl2",
                destinations=["d2"],
            ),
        },
    )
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
                CampaignPermission.CARD_SEND.value,
            ],
            allowed_targets=["t1"],
            allowed_destinations=["d1"],
        )
        adm_h = {"Cookie": f"edbridge_session={await bridge.auth.create_session(admin.user_id)}"}
        mem_h = {"Cookie": f"edbridge_session={await bridge.auth.create_session(member.user_id)}"}

        # Seed deliveries across c1/c2, destinations d1/d2, retryable & non-retryable
        enq = await bridge.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "campaign_id": "c1",
                    "destination_id": "d1",
                    "message": OutboundMessage(
                        title="Budget exceeded",
                        description="Too large",
                        extensions={"non_retryable": True},
                    ).model_dump(mode="json"),
                    "events": [
                        InternalEvent(
                            event_type="x.ev", source_id="s", target_id="t1"
                        ).model_dump(mode="json")
                    ],
                    "status": "dead_letter",
                    "attempts": 1,
                    "max_attempts": 1,
                    "error": "Template budget exceeded",
                },
                {
                    "route_id": "r1",
                    "campaign_id": "c1",
                    "destination_id": "d1",
                    "message": OutboundMessage(title="Normal retry", description="x").model_dump(
                        mode="json"
                    ),
                    "events": [
                        InternalEvent(
                            event_type="x.ev", source_id="s", target_id="t1"
                        ).model_dump(mode="json")
                    ],
                    "status": "pending",
                },
                {
                    "route_id": "r2",
                    "campaign_id": "c2",
                    "destination_id": "d2",
                    "message": OutboundMessage(title="C2 item", description="secret").model_dump(
                        mode="json"
                    ),
                    "events": [
                        InternalEvent(
                            event_type="x.ev", source_id="s", target_id="t2"
                        ).model_dump(mode="json")
                    ],
                    "status": "dead_letter",
                },
            ]
        )
        budget_did, pending_did, c2_did = enq[0][0], enq[1][0], enq[2][0]

        # Seed history across c1/c2 and ok/error
        await bridge.state.record_run(
            run_id="run-c1-ok",
            route_id="r1",
            campaign_id="c1",
            targets=["t1"],
            trigger_mode=TriggerMode.MANUAL.value,
            status="ok",
            events_in=2,
            messages_out=1,
            duration_ms=5.2,
        )
        await bridge.state.record_run(
            run_id="run-c1-err",
            route_id="r1",
            campaign_id="c1",
            targets=["t1"],
            trigger_mode=TriggerMode.EVENT_DRIVEN.value,
            status="error",
            events_in=1,
            messages_out=0,
            duration_ms=12.4,
            error="boom",
        )
        await bridge.state.record_run(
            run_id="run-c2-err",
            route_id="r2",
            campaign_id="c2",
            targets=["t2"],
            trigger_mode=TriggerMode.MANUAL.value,
            status="error",
            events_in=1,
            messages_out=0,
            duration_ms=8.1,
            error="c2-secret",
        )

        app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(app)) as client:
            # Admin filter by campaign_id & destination_id & status
            r_all = await client.get("/api/v1/deliveries?status=all", headers=adm_h)
            assert r_all.status == 200
            by_id = {it["delivery_id"]: it for it in (await r_all.json())["deliveries"]}
            assert by_id[budget_did]["non_retryable"] is True
            assert by_id[pending_did]["non_retryable"] is False
            assert by_id[c2_did]["non_retryable"] is False

            r_c2 = await client.get(
                "/api/v1/deliveries?status=dead_letter&campaign_id=c2&destination_id=d2",
                headers=adm_h,
            )
            assert r_c2.status == 200
            c2_items = (await r_c2.json())["deliveries"]
            assert [it["delivery_id"] for it in c2_items] == [c2_did]

            r_r1_pend = await client.get(
                "/api/v1/deliveries?status=pending&route_id=r1", headers=adm_h
            )
            assert r_r1_pend.status == 200
            assert [it["delivery_id"] for it in (await r_r1_pend.json())["deliveries"]] == [
                pending_did
            ]

            # Member cannot bypass RBAC via campaign_id/route_id/destination_id filters
            r_mem_c2 = await client.get(
                "/api/v1/deliveries?status=all&campaign_id=c2&route_id=r2&destination_id=d2",
                headers=mem_h,
            )
            assert r_mem_c2.status == 200
            assert (await r_mem_c2.json())["deliveries"] == []

            r_mem_c1 = await client.get("/api/v1/deliveries?status=all", headers=mem_h)
            assert r_mem_c1.status == 200
            mem_ids = {it["delivery_id"] for it in (await r_mem_c1.json())["deliveries"]}
            assert mem_ids == {budget_did, pending_did}

            # History filters: admin
            rh_err = await client.get("/api/v1/history?status=error", headers=adm_h)
            assert rh_err.status == 200
            assert {r["run_id"] for r in (await rh_err.json())["history"]} == {
                "run-c1-err",
                "run-c2-err",
            }
            rh_c2 = await client.get(
                "/api/v1/history?campaign_id=c2&status=error", headers=adm_h
            )
            assert rh_c2.status == 200
            assert [r["run_id"] for r in (await rh_c2.json())["history"]] == ["run-c2-err"]

            # History filters: member fails closed on c2
            rh_mem_c2 = await client.get(
                "/api/v1/history?campaign_id=c2", headers=mem_h
            )
            assert rh_mem_c2.status == 200
            assert (await rh_mem_c2.json())["history"] == []

            rh_mem_err = await client.get(
                "/api/v1/history?status=error", headers=mem_h
            )
            assert rh_mem_err.status == 200
            assert [r["run_id"] for r in (await rh_mem_err.json())["history"]] == ["run-c1-err"]

            # Empty comma status list is rejected with HTTP 400
            r_empty_status = await client.get("/api/v1/deliveries?status=,,,", headers=adm_h)
            assert r_empty_status.status == 400

            # Non-admin counts remain unfiltered across all authorized statuses
            r_mem_dl = await client.get(
                "/api/v1/deliveries?status=dead_letter", headers=mem_h
            )
            assert r_mem_dl.status == 200
            mem_dl_body = await r_mem_dl.json()
            assert [it["delivery_id"] for it in mem_dl_body["deliveries"]] == [budget_did]
            assert mem_dl_body["counts"]["dead_letter"] == 1
            assert mem_dl_body["counts"]["pending"] == 1

            # Starvation regression: 505 newer inaccessible c2 rows must NOT hide c1 rows
            bulk_c2 = [
                {
                    "route_id": "r2",
                    "campaign_id": "c2",
                    "destination_id": "d2",
                    "message": OutboundMessage(title=f"Flood {i}").model_dump(mode="json"),
                    "events": [
                        InternalEvent(
                            event_type="x.ev", source_id="s", target_id="t2"
                        ).model_dump(mode="json")
                    ],
                    "status": "pending",
                }
                for i in range(505)
            ]
            await bridge.state.enqueue_outbound(bulk_c2)
            r_mem_after = await client.get(
                "/api/v1/deliveries?status=all&limit=10", headers=mem_h
            )
            assert r_mem_after.status == 200
            after_body = await r_mem_after.json()
            assert {it["delivery_id"] for it in after_body["deliveries"]} == {
                budget_did,
                pending_did,
            }
            assert after_body["counts"]["dead_letter"] == 1
            assert after_body["counts"]["pending"] == 1

            # handle_reconcile_delivery returns 503 if runtime generation lease fails
            from contextlib import asynccontextmanager
            from unittest.mock import patch

            @asynccontextmanager
            async def _failing_gen():
                raise RuntimeError("reload in progress")
                yield  # pragma: no cover

            with patch.object(bridge, "acquire_runtime_generation", _failing_gen):
                r_503 = await client.post(
                    f"/api/v1/deliveries/{pending_did}/reconcile",
                    json={"action": "mark_delivered"},
                    headers=adm_h,
                )
            assert r_503.status == 503
    finally:
        await bridge.shutdown()
