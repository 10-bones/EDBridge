"""Tests for Discord App sink, Ed25519 HTTP interactions, role RBAC, and Gateway WS."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    DiscordAppInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
)
from edbridge.core.events import MessageAction, OutboundMessage
from edbridge.interfaces.discord_app import (
    DiscordAppInterface,
    DiscordGatewayClient,
    DiscordInteractionHandler,
    build_slash_commands,
    verify_discord_signature,
)
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.discord import DiscordPlugin
from edbridge.plugins.discord.embeds import build_action_components, build_app_message_payload
from edbridge.sdk import SimplePlugin


def _gen_discord_ed25519_keypair() -> tuple[Ed25519PrivateKey, str]:
    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    return priv, pub_hex


def _sign_discord_body(priv: Ed25519PrivateKey, timestamp: str, raw_body: bytes) -> str:
    return priv.sign(timestamp.encode("utf-8") + raw_body).hex()


def test_ed25519_signature_verification_and_button_serialization() -> None:
    priv, pub_hex = _gen_discord_ed25519_keypair()
    body = b'{"type":1}'
    ts = "1700000000"
    sig = _sign_discord_body(priv, ts, body)

    assert verify_discord_signature(pub_hex, ts, body, sig) is True
    assert verify_discord_signature(pub_hex, ts, b'{"type":2}', sig) is False
    assert verify_discord_signature(pub_hex, "1700000001", body, sig) is False
    assert verify_discord_signature(pub_hex, ts, body, "00" * 64) is False
    assert verify_discord_signature("not-hex", ts, body, sig) is False
    assert verify_discord_signature("", ts, body, sig) is False

    # Button serialization into Action Rows (5 per row max)
    actions = [
        MessageAction(
            label="Refresh Now", action="trigger_route", ref="ops_digest", style="primary"
        ),
        MessageAction(label="Fire Sync", action="fire_timer", ref="t-1", style="secondary"),
        MessageAction(label="Open Docs", action="link", ref="https://example.org", style="link"),
    ]
    rows = build_action_components(actions)
    assert len(rows) == 1
    assert rows[0]["type"] == 1
    comps = rows[0]["components"]
    assert comps[0]["custom_id"] == "edb:trigger:ops_digest"
    assert comps[0]["style"] == 1
    assert comps[1]["custom_id"] == "edb:timer:t-1"
    assert comps[2]["style"] == 5
    assert comps[2]["url"] == "https://example.org"

    payload = build_app_message_payload(
        OutboundMessage(title="Hello", description="Body", actions=actions)
    )
    assert len(payload["embeds"]) == 1
    assert len(payload["components"]) == 1

    cmds = build_slash_commands("edbridge")
    assert cmds[0]["name"] == "edbridge"
    sub_names = {opt["name"] for opt in cmds[0]["options"]}
    assert {"status", "routes", "trigger", "timers"} <= sub_names


@pytest.mark.asyncio
async def test_discord_app_sink_post_patch_buttons_and_format_probe() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None, str]] = []
    mock_app = web.Application()

    async def handle_channel(request: web.Request) -> web.Response:
        calls.append(("GET", request.path, None, request.headers.get("Authorization", "")))
        return web.json_response({"id": request.match_info["cid"], "name": "ops-alerts"})

    async def handle_post_msg(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("POST", request.path, body, request.headers.get("Authorization", "")))
        return web.json_response({"id": "msg-9001"}, status=200)

    async def handle_patch_msg(request: web.Request) -> web.Response:
        body = await request.json()
        calls.append(("PATCH", request.path, body, request.headers.get("Authorization", "")))
        return web.json_response({"id": request.match_info["mid"]}, status=200)

    mock_app.router.add_get("/api/v10/channels/{cid}", handle_channel)
    mock_app.router.add_post("/api/v10/channels/{cid}/messages", handle_post_msg)
    mock_app.router.add_patch("/api/v10/channels/{cid}/messages/{mid}", handle_patch_msg)

    async with TestServer(mock_app) as mock_srv:
        base_url = str(mock_srv.make_url("/api/v10"))
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=":memory:",
                network=OutboundNetworkPolicy(allow_private_networks=True),
            ),
            destinations={
                "bot_ops": DestinationEntryConfig(
                    plugin="discord.app",
                    settings={
                        "channel_id": "123456789",
                        "bot_token": "bot-secret-token",
                        "api_base_url": base_url,
                    },
                )
            },
        )
        bridge = BridgeApp(cfg, plugins=[DiscordPlugin()], discover_entrypoints=False)
        await bridge.startup(start_sources=False, start_interfaces=False)
        try:
            # Live format probe verifies Bot auth and channel name
            probe = await bridge.probe_destination_format("bot_ops")
            assert probe["queried"] is True
            assert probe["format"]["display_name"] == "Discord App · #ops-alerts"

            # Initial POST includes interactive buttons
            msg1 = OutboundMessage(
                title="Service Status",
                description="All nominal.",
                post_mode="update_or_create",
                update_key="svc-card",
                actions=[
                    MessageAction(
                        label="Refresh",
                        action="trigger_route",
                        ref="svc_route",
                        style="primary",
                    )
                ],
            )
            r1 = await bridge.pipeline.deliver_single("bot_ops", msg1)
            assert r1.success is True
            assert r1.updated is False
            assert r1.external_message_id == "msg-9001"

            # Second delivery edits same message via PATCH and clears components when empty
            msg2 = OutboundMessage(
                title="Service Status (Updated)",
                description="Updated.",
                post_mode="update_or_create",
                update_key="svc-card",
                actions=[],
            )
            r2 = await bridge.pipeline.deliver_single("bot_ops", msg2)
            assert r2.success is True
            assert r2.updated is True
            assert r2.external_message_id == "msg-9001"

            post_calls = [c for c in calls if c[0] == "POST"]
            patch_calls = [c for c in calls if c[0] == "PATCH"]
            assert len(post_calls) == 1
            assert post_calls[0][3] == "Bot bot-secret-token"
            assert post_calls[0][2]["components"][0]["components"][0]["custom_id"] == (
                "edb:trigger:svc_route"
            )
            assert len(patch_calls) == 1
            assert patch_calls[0][1] == "/api/v10/channels/123456789/messages/msg-9001"
            assert patch_calls[0][2]["components"] == []
        finally:
            await bridge.shutdown()


@pytest.mark.asyncio
async def test_discord_http_interactions_rbac_commands_and_buttons() -> None:
    priv, pub_hex = _gen_discord_ed25519_keypair()

    class _NoopSinkPlugin(SimplePlugin):
        plugin_id = "noop_sink"
        name = "Noop Sink"
        description = "Test capture sink"
        sinks = ["noop.sink"]

        async def send(
            self,
            message: OutboundMessage,
            *,
            destination_id: str,
            settings: dict[str, Any],
            events: list[Any] | None = None,
        ) -> Any:
            from edbridge.core.events import DeliveryReceipt

            return DeliveryReceipt(destination_id=destination_id, success=True)

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        interfaces=InterfacesConfig(
            discord_app=DiscordAppInterfaceConfig(
                enabled=True,
                mode="http",
                public_key=pub_hex,
                admin_role_ids=["role-admin"],
                role_routes={"role-ops": ["ops_report"]},
            )
        ),
        destinations={"noop_out": DestinationEntryConfig(plugin="noop.sink")},
        routes={
            "ops_report": RouteEntryConfig(
                mode="manual",
                formatter="default",
                destinations=["noop_out"],
            ),
            "admin_only": RouteEntryConfig(
                mode="manual",
                formatter="default",
                destinations=["noop_out"],
            ),
        },
    )
    bridge = BridgeApp(cfg, plugins=[_NoopSinkPlugin()], discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(bridge, ui_enabled=False)

    async def _post_signed(client: TestClient, payload: dict[str, Any]) -> Any:
        raw = json.dumps(payload).encode("utf-8")
        ts = "1700000123"
        sig = _sign_discord_body(priv, ts, raw)
        return await client.post(
            "/discord/interactions",
            data=raw,
            headers={
                "Content-Type": "application/json",
                "X-Signature-Timestamp": ts,
                "X-Signature-Ed25519": sig,
            },
        )

    try:
        async with TestClient(TestServer(web_app)) as client:
            # 1. Invalid signature -> 401
            r_bad = await client.post(
                "/discord/interactions",
                data=b'{"type":1}',
                headers={
                    "X-Signature-Timestamp": "1700000123",
                    "X-Signature-Ed25519": "00" * 64,
                },
            )
            assert r_bad.status == 401

            # 2. Signed PING -> PONG
            r_ping = await _post_signed(client, {"type": 1})
            assert r_ping.status == 200
            assert await r_ping.json() == {"type": 1}

            # 3. /edbridge status -> ephemeral embed
            r_st = await _post_signed(
                client,
                {
                    "type": 2,
                    "member": {"roles": ["role-ops"], "user": {"id": "u1", "username": "alice"}},
                    "data": {"name": "edbridge", "options": [{"type": 1, "name": "status"}]},
                },
            )
            assert r_st.status == 200
            st_body = await r_st.json()
            assert st_body["type"] == 4
            assert st_body["data"]["flags"] == 64
            assert st_body["data"]["embeds"][0]["title"].endswith("Status")

            # 4. /edbridge routes -> role-ops only sees ops_report
            r_rt = await _post_signed(
                client,
                {
                    "type": 2,
                    "member": {"roles": ["role-ops"], "user": {"id": "u1", "username": "alice"}},
                    "data": {"name": "edbridge", "options": [{"type": 1, "name": "routes"}]},
                },
            )
            rt_body = await r_rt.json()
            assert "ops_report" in rt_body["data"]["content"]
            assert "admin_only" not in rt_body["data"]["content"]

            # 5. /edbridge trigger ops_report -> allowed for role-ops
            r_ok = await _post_signed(
                client,
                {
                    "type": 2,
                    "member": {"roles": ["role-ops"], "user": {"id": "u1", "username": "alice"}},
                    "data": {
                        "name": "edbridge",
                        "options": [
                            {
                                "type": 1,
                                "name": "trigger",
                                "options": [
                                    {"name": "route_id", "value": "ops_report"},
                                    {"name": "dry_run", "value": True},
                                ],
                            }
                        ],
                    },
                },
            )
            ok_body = await r_ok.json()
            assert "Route Triggered: ops_report" in ok_body["data"]["embeds"][0]["title"]

            # 6. /edbridge trigger admin_only -> denied for role-ops
            r_deny = await _post_signed(
                client,
                {
                    "type": 2,
                    "member": {"roles": ["role-ops"], "user": {"id": "u1", "username": "alice"}},
                    "data": {
                        "name": "edbridge",
                        "options": [
                            {
                                "type": 1,
                                "name": "trigger",
                                "options": [{"name": "route_id", "value": "admin_only"}],
                            }
                        ],
                    },
                },
            )
            deny_body = await r_deny.json()
            assert "Access denied" in deny_body["data"]["content"]

            # 7. Button click (MESSAGE_COMPONENT) by admin role succeeds on admin_only
            r_btn = await _post_signed(
                client,
                {
                    "type": 3,
                    "member": {"roles": ["role-admin"], "user": {"id": "u2", "username": "bob"}},
                    "data": {"custom_id": "edb:trigger:admin_only"},
                },
            )
            btn_body = await r_btn.json()
            assert "Route Triggered: admin_only" in btn_body["data"]["embeds"][0]["title"]
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_discord_gateway_ws_identify_heartbeat_and_interaction_callback() -> None:
    received_identify: list[dict[str, Any]] = []
    received_callbacks: list[dict[str, Any]] = []
    registered_cmds: list[Any] = []
    done_event = asyncio.Event()

    mock_discord = web.Application()

    async def handle_put_cmds(request: web.Request) -> web.Response:
        registered_cmds.append(await request.json())
        return web.json_response({"ok": True})

    async def handle_callback(request: web.Request) -> web.Response:
        body = await request.json()
        received_callbacks.append(body)
        done_event.set()
        return web.Response(status=204)

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # Send OP 10 HELLO with fast heartbeat for test
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 200}})
        # Wait for OP 2 IDENTIFY from client
        first = await ws.receive_json()
        received_identify.append(first)
        # Dispatch an INTERACTION_CREATE event
        await ws.send_json(
            {
                "op": 0,
                "s": 1,
                "t": "INTERACTION_CREATE",
                "d": {
                    "id": "inter-777",
                    "token": "tok-abc",
                    "type": 2,
                    "member": {"roles": ["r-admin"], "user": {"id": "u9", "username": "gw"}},
                    "data": {"name": "edbridge", "options": [{"type": 1, "name": "status"}]},
                },
            }
        )
        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        await ws.close()
        return ws

    mock_discord.router.add_put(
        "/api/v10/applications/{aid}/guilds/{gid}/commands", handle_put_cmds
    )
    mock_discord.router.add_post("/api/v10/interactions/{iid}/{tok}/callback", handle_callback)
    mock_discord.router.add_get("/gateway", handle_ws)

    async with TestServer(mock_discord) as srv:
        api_base = str(srv.make_url("/api/v10"))
        ws_url = str(srv.make_url("/gateway")).replace("http://", "ws://")

        dcfg = DiscordAppInterfaceConfig(
            enabled=True,
            mode="gateway",
            application_id="app-123",
            bot_token="gw-secret-tok",
            api_base_url=api_base,
            guild_ids=["guild-42"],
            admin_role_ids=["r-admin"],
        )
        bridge = BridgeApp(
            BridgeConfig(app=AppSettings(database_path=":memory:")),
            plugins=[],
            discover_entrypoints=False,
        )
        await bridge.startup(start_sources=False, start_interfaces=False)
        try:
            # Verify slash command registration via DiscordAppInterface
            iface = DiscordAppInterface(dcfg)
            iface._session = aiohttp.ClientSession()
            try:
                assert await iface.register_commands() is True
                assert len(registered_cmds) == 1
                assert registered_cmds[0][0]["name"] == "edbridge"
            finally:
                await iface.stop()

            # Verify Gateway WS handshake + INTERACTION_CREATE callback roundtrip
            async with aiohttp.ClientSession() as session:
                handler = DiscordInteractionHandler(bridge, dcfg)
                gw = DiscordGatewayClient(dcfg, handler, session, gateway_url_override=ws_url)
                await gw.run_single_session(ws_url)

            assert len(received_identify) == 1
            assert received_identify[0]["op"] == 2
            assert received_identify[0]["d"]["intents"] == 0
            assert len(received_callbacks) == 1
            assert received_callbacks[0]["type"] == 4
            assert received_callbacks[0]["data"]["flags"] == 64
        finally:
            await bridge.shutdown()
