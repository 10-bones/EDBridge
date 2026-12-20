"""Tests for Campaigns, Destination Bundles, media/aggregates, granular RBAC, and sinks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignMembership,
    CampaignPermission,
    Role,
    User,
    can_access_destination,
    can_access_target,
    has_campaign_permission,
)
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
    TargetEntryConfig,
)
from edbridge.core.events import InternalEvent, MessageMedia, OutboundMessage
from edbridge.core.templates import ReportTemplate, preview_template
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins
from edbridge.plugins.generic_webhook import GenericWebhookSink
from edbridge.plugins.ntfy import _format_body
from edbridge.plugins.twilio_sms import _format_sms


def test_aggregates_media_tags_and_campaign_context() -> None:
    ev = InternalEvent(
        event_type="custom.metric",
        source_id="manual",
        data={"scores": [10, 20, 30]},
        context={
            "campaign": {"name": "Ops Alpha", "tag": "alpha"},
            "sources": {"src_b": {"data": {"status": "online"}}},
        },
    )
    tpl = ReportTemplate(
        template_id="agg",
        title="{{campaign.name}} — {{sources.src_b.data.status}}",
        body="avg={{avg(data.scores)}} min={{min(data.scores)}} max={{max(data.scores)}}",
        media=[MessageMedia(url="https://example.com/{{campaign.tag}}.png", alt_text="banner")],
        tags=["#{{campaign.tag}}", "status"],
    )
    out = preview_template(tpl, [ev])
    msg = out["previews"][0]["message"]
    assert msg["title"] == "Ops Alpha — online"
    assert msg["description"] == "avg=20 min=10 max=30"
    assert msg["media"][0]["url"] == "https://example.com/alpha.png"
    assert msg["tags"] == ["alpha", "status"]


def test_destination_bundle_resolution_and_acls() -> None:
    cfg = BridgeConfig(
        targets={
            "t1": TargetEntryConfig(plugin="edsm.system"),
            "t2": TargetEntryConfig(plugin="inara.cmdr"),
        },
        destinations={
            "d_draft": DestinationEntryConfig(plugin="webhook.generic"),
            "d_pub": DestinationEntryConfig(plugin="ntfy.push"),
            "d_sms": DestinationEntryConfig(plugin="sms.twilio"),
        },
        destination_groups={
            "g_alerts": DestinationGroupConfig(
                name="Alerts", destinations=["d_pub", "d_sms", "d_pub"]
            )
        },
        campaigns={
            "c1": CampaignConfig(
                name="C1",
                targets=["t1", "t2"],
                destinations=["d_draft"],
                destination_groups=["g_alerts"],
            )
        },
    )
    assert cfg.resolve_destinations(["d_draft"], ["g_alerts"]) == ["d_draft", "d_pub", "d_sms"]

    author = User(
        user_id="u1",
        username="bob",
        role=Role.COMMANDER,
        memberships={
            "c1": CampaignMembership(
                campaign_id="c1",
                permissions=[
                    CampaignPermission.CAMPAIGN_VIEW.value,
                    CampaignPermission.CARD_CREATE.value,
                    CampaignPermission.CARD_EDIT.value,
                ],
                allowed_targets=["t1"],
                allowed_destinations=["d_draft"],
            )
        },
    )
    assert has_campaign_permission(author, "c1", CampaignPermission.CARD_EDIT)
    assert not has_campaign_permission(author, "c1", CampaignPermission.CARD_SEND)
    assert can_access_target(author, "t1", cfg)
    assert not can_access_target(author, "t2", cfg)
    assert can_access_destination(author, "d_draft", cfg)
    assert not can_access_destination(author, "d_pub", cfg)


async def test_http_granular_rbac_and_anti_escalation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "rbac.db")),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
        plugins={"raven_colonial": PluginEntryConfig(settings={"poll_interval_seconds": 0})},
        targets={
            "t_ok": TargetEntryConfig(plugin="edsm.system", settings={"system_name": "Sol"}),
            "t_secret": TargetEntryConfig(plugin="inara.cmdr"),
        },
        destinations={
            "d_ok": DestinationEntryConfig(plugin="webhook.generic"),
            "d_secret": DestinationEntryConfig(plugin="ntfy.push"),
        },
        templates={"card1": {"template_id": "card1", "title": "Hi", "campaign_id": "camp1"}},
        routes={
            "r_ok": RouteEntryConfig(
                mode="manual",
                campaign_id="camp1",
                targets=["t_ok"],
                formatter="card1",
                destinations=["d_ok"],
            ),
            "r_secret": RouteEntryConfig(
                mode="manual",
                campaign_id="camp1",
                targets=["t_ok"],
                formatter="card1",
                destinations=["d_secret"],
            ),
        },
        campaigns={
            "camp1": CampaignConfig(
                name="Camp 1",
                targets=["t_ok", "t_secret"],
                destinations=["d_ok", "d_secret"],
                templates=["card1"],
                routes=["r_ok", "r_secret"],
            )
        },
    )
    bridge = BridgeApp(cfg, plugins=get_builtin_plugins(), config_path=cfg_path)
    await bridge.startup(start_sources=False)
    await bridge.auth.create_user("admin", "adminpass", role=Role.ADMIN)
    bob = await bridge.auth.create_user("bob", "bobpass1", role=Role.COMMANDER)
    await bridge.auth.set_campaign_membership(
        bob.user_id,
        "camp1",
        permissions=[
            CampaignPermission.CAMPAIGN_VIEW.value,
            CampaignPermission.CARD_EDIT.value,
            CampaignPermission.ROUTE_MANAGE.value,
        ],
        allowed_targets=["t_ok"],
        allowed_destinations=["d_ok"],
    )

    web_app = create_web_app(bridge, api_token="", ui_enabled=False)
    async with TestClient(TestServer(web_app)) as client:
        login = await client.post(
            "/api/v1/auth/login", json={"username": "bob", "password": "bobpass1"}
        )
        assert login.status == 200

        # Bob only sees allowed resources (no secrets, no t_secret/d_secret)
        res = await (await client.get("/api/v1/resources")).json()
        assert [t["target_id"] for t in res["targets"]] == ["t_ok"]
        assert [d["destination_id"] for d in res["destinations"]] == ["d_ok"]

        # Bob can dry-run r_ok? Wait: r_ok has only allowed target t_ok, so dry_run passes auth
        # Bob CANNOT live-send (missing card.send)
        send_resp = await client.post("/api/v1/routes/r_ok/trigger", json={"dry_run": False})
        assert send_resp.status == 403

        # Bob CANNOT create a new card (only has card.edit, not card.create)
        create_resp = await client.put(
            "/api/v1/templates/card_new", json={"title": "New", "campaign_id": "camp1"}
        )
        assert create_resp.status == 403

        # Bob CANNOT escalate by editing a route to point at d_secret or t_secret
        esc_resp = await client.put(
            "/api/v1/config/routes/r_ok",
            json={
                "mode": "manual",
                "campaign_id": "camp1",
                "targets": ["t_ok"],
                "formatter": "card1",
                "destinations": ["d_secret"],
            },
        )
        assert esc_resp.status == 403

        # Bob CANNOT access global admin config
        assert (await client.get("/api/v1/config")).status == 403

    await bridge.shutdown()


async def test_generic_webhook_and_formatters() -> None:
    received: list[dict[str, Any]] = []

    async def _hook(request: web.Request) -> web.Response:
        received.append(await request.json())
        return web.json_response({"ok": True})

    srv_app = web.Application()
    srv_app.router.add_post("/hook", _hook)
    msg = OutboundMessage(
        title="Build Alert",
        description="Delivered **500t**",
        media=[MessageMedia(url="https://example.com/a.png")],
        tags=["ed"],
    )
    assert "Delivered **500t**" in _format_body(msg)
    assert "Build Alert" in _format_sms(msg)

    async with TestClient(TestServer(srv_app)) as client:
        sink = GenericWebhookSink(client.session)
        receipt = await sink.send(
            msg,
            destination_id="wh1",
            settings={"webhook_url": str(client.make_url("/hook"))},
        )
        assert receipt.success
        assert received[0]["title"] == "Build Alert"
        assert received[0]["tags"] == ["ed"]
