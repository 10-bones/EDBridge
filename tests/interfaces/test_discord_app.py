"""Tests for Discord App sink, Ed25519 HTTP interactions, role RBAC, and Gateway WS."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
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
    load_config,
)
from edbridge.core.config_manager import MASK_SENTINEL
from edbridge.core.events import InternalEvent, MessageAction, OutboundMessage
from edbridge.core.manifest import evaluate_message_against_format
from edbridge.core.templates import ReportTemplate, preview_template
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
    ts = str(int(time.time()))
    sig = _sign_discord_body(priv, ts, body)

    assert verify_discord_signature(pub_hex, ts, body, sig) is True
    assert verify_discord_signature(pub_hex, ts, b'{"type":2}', sig) is False
    assert verify_discord_signature(pub_hex, str(int(ts) + 1), body, sig) is False
    assert verify_discord_signature(pub_hex, ts, body, "00" * 64) is False
    assert verify_discord_signature("not-hex", ts, body, sig) is False
    assert verify_discord_signature("", ts, body, sig) is False
    # Stale timestamp must be rejected even with a valid cryptographic signature
    stale_ts = "1700000000"
    stale_sig = _sign_discord_body(priv, stale_ts, body)
    assert verify_discord_signature(pub_hex, stale_ts, body, stale_sig) is False

    # Button serialization into Action Rows (5 per row max), deduplication, and URL validation
    actions = [
        MessageAction(
            label="Refresh Now", action="trigger_route", ref="ops_digest", style="primary"
        ),
        MessageAction(
            label="Refresh Again", action="trigger_route", ref="ops_digest", style="secondary"
        ),
        MessageAction(label="Fire Sync", action="fire_timer", ref="t-1", style="secondary"),
        MessageAction(label="Open Docs", action="link", ref="https://example.org", style="link"),
        MessageAction(label="Bad JS Link", action="link", ref="javascript:alert(1)", style="link"),
        MessageAction(label="Missing Scheme", action="link", ref="example.org", style="link"),
    ]
    rows = build_action_components(actions)
    assert len(rows) == 1
    assert rows[0]["type"] == 1
    comps = rows[0]["components"]
    assert len(comps) == 4  # invalid link URLs dropped safely
    assert comps[0]["custom_id"] == "edb:trigger:ops_digest"
    assert comps[0]["style"] == 1
    assert comps[1]["custom_id"] == "edb:trigger:ops_digest#2"
    assert comps[2]["custom_id"] == "edb:timer:t-1"
    assert comps[3]["style"] == 5
    assert comps[3]["url"] == "https://example.org"

    # Format diagnostics: discord.app validates link URLs & duplicates; discord.webhook adapts
    app_spec = DiscordPlugin.manifest.destination_formats["discord.app"]
    webhook_spec = DiscordPlugin.manifest.destination_formats["discord.webhook"]
    assert app_spec.supports_actions is True
    assert webhook_spec.supports_actions is False
    app_check = evaluate_message_against_format(
        OutboundMessage(title="Hello", description="Body", actions=actions), app_spec
    )
    assert app_check["ok"] is False
    assert any("http:// or https://" in e for e in app_check["errors"])
    assert any("duplicates target 'ops_digest'" in w for w in app_check["warnings"])
    wh_check = evaluate_message_against_format(
        OutboundMessage(title="Hello", description="Body", actions=actions[:1]), webhook_spec
    )
    assert wh_check["ok"] is True
    assert any("ignored by this destination" in a for a in wh_check["adaptations"])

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
        ts = str(int(time.time()))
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

            # 7. Button click (MESSAGE_COMPONENT) by admin role succeeds (even with #2 suffix)
            r_btn = await _post_signed(
                client,
                {
                    "type": 3,
                    "member": {"roles": ["role-admin"], "user": {"id": "u2", "username": "bob"}},
                    "data": {"custom_id": "edb:trigger:admin_only#2"},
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


def test_template_actions_interpolation_and_preview() -> None:
    tpl = ReportTemplate(
        template_id="deploy_alert",
        name="Deploy Alert",
        title="Release {{data.service}}",
        body="Version **{{data.version}}** deployed.",
        actions=[
            MessageAction(
                label="Redeploy {{data.service}}",
                action="trigger_route",
                ref="deploy_route",
                style="primary",
            ),
            MessageAction(
                label="Open Runbook",
                action="link",
                ref="{{data.runbook_url}}",
                style="link",
            ),
            MessageAction(
                label="Empty Link Skipped",
                action="link",
                ref="{{data.missing_url}}",
                style="link",
            ),
        ],
    )
    ev = InternalEvent(
        event_type="devops.release",
        source_id="ci",
        data={
            "service": "api-gw",
            "version": "2.4.1",
            "runbook_url": "https://runbooks.example.org/api-gw",
        },
    )
    result = preview_template(tpl, [ev])
    assert result["count"] == 1
    entry = result["previews"][0]
    msg_actions = entry["message"]["actions"]
    discord_actions = entry["discord"]["actions"]
    assert len(msg_actions) == 2
    assert discord_actions == msg_actions
    assert msg_actions[0] == {
        "label": "Redeploy api-gw",
        "action": "trigger_route",
        "ref": "deploy_route",
        "style": "primary",
    }
    assert msg_actions[1] == {
        "label": "Open Runbook",
        "action": "link",
        "ref": "https://runbooks.example.org/api-gw",
        "style": "link",
    }


@pytest.mark.asyncio
async def test_studio_discord_app_config_api_and_register_commands(tmp_path: Path) -> None:
    _priv, pub_hex = _gen_discord_ed25519_keypair()
    registered: list[tuple[str, str, Any]] = []
    fail_register = False
    mock_discord = web.Application()

    async def handle_put_cmds(request: web.Request) -> web.Response:
        if fail_register:
            return web.json_response({"message": "401: Unauthorized"}, status=401)
        registered.append(
            (request.path, request.headers.get("Authorization", ""), await request.json())
        )
        return web.json_response({"ok": True})

    mock_discord.router.add_put(
        "/api/v10/applications/{aid}/guilds/{gid}/commands", handle_put_cmds
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "app:\n"
        f"  database_path: \"{(tmp_path / 'state.db').as_posix()}\"\n"
        "  network:\n"
        "    allow_private_networks: true\n"
        "interfaces:\n"
        "  http:\n"
        "    auth_mode: local\n"
        "routes:\n"
        "  ops_digest:\n"
        "    mode: manual\n"
        "    formatter: default\n",
        encoding="utf-8",
    )

    bridge = BridgeApp(
        load_config(cfg_path),
        config_path=cfg_path,
        plugins=[],
        discover_entrypoints=False,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(bridge, ui_enabled=False)

    try:
        async with TestServer(mock_discord) as mock_srv, TestClient(TestServer(web_app)) as client:
            api_base = str(mock_srv.make_url("/api/v10"))

            # 1. GET initial status
            r_get = await client.get("/api/v1/interfaces/discord-app")
            assert r_get.status == 200
            initial = await r_get.json()
            assert initial["config"]["enabled"] is False
            assert initial["has_bot_token"] is False
            assert "ops_digest" in initial["routes"]
            assert initial["slash_commands"][0]["name"] == "edbridge"

            # 2. Registering before configuring credentials fails cleanly with 400
            r_reg_err = await client.post("/api/v1/interfaces/discord-app/register-commands")
            assert r_reg_err.status == 400

            # 3. Validation failures: bad command_name, malformed public_key, HTTP without pubkey
            r_bad_cmd = await client.put(
                "/api/v1/interfaces/discord-app", json={"command_name": "Bad Name!"}
            )
            assert r_bad_cmd.status == 400
            r_bad_pub = await client.put(
                "/api/v1/interfaces/discord-app", json={"public_key": "not-a-hex-key"}
            )
            assert r_bad_pub.status == 400
            r_missing_pub = await client.put(
                "/api/v1/interfaces/discord-app", json={"enabled": True, "mode": "http"}
            )
            assert r_missing_pub.status == 400

            # 4. PUT full configuration including bot_token and role_routes
            r_put = await client.put(
                "/api/v1/interfaces/discord-app",
                json={
                    "enabled": True,
                    "mode": "http",
                    "public_key": pub_hex,
                    "command_name": "opsbot",
                    "application_id": "app-999",
                    "bot_token": "secret-bot-tok",
                    "api_base_url": api_base,
                    "guild_ids": ["g-1"],
                    "role_routes": {"r-ops": ["ops_digest"]},
                },
            )
            assert r_put.status == 200
            saved = await r_put.json()
            assert saved["ok"] is True
            assert saved["has_bot_token"] is True
            assert saved["config"]["bot_token"] == MASK_SENTINEL
            assert saved["config"]["command_name"] == "opsbot"
            assert saved["config"]["role_routes"] == {"r-ops": ["ops_digest"]}

            # 5. Subsequent PUT with MASK_SENTINEL preserves stored bot_token
            r_put2 = await client.put(
                "/api/v1/interfaces/discord-app",
                json={
                    "bot_token": MASK_SENTINEL,
                    "admin_role_ids": ["r-admin"],
                },
            )
            assert r_put2.status == 200
            assert bridge.config.interfaces.discord_app.bot_token == "secret-bot-tok"
            assert bridge.config.interfaces.discord_app.admin_role_ids == ["r-admin"]

            # 6. Trigger immediate slash command registration
            r_reg = await client.post("/api/v1/interfaces/discord-app/register-commands")
            assert r_reg.status == 200
            reg_body = await r_reg.json()
            assert reg_body["ok"] is True
            assert reg_body["command_name"] == "opsbot"
            assert reg_body["scope"] == "guild"
            assert len(registered) == 1
            assert registered[0][0] == "/api/v10/applications/app-999/guilds/g-1/commands"
            assert registered[0][1] == "Bot secret-bot-tok"
            assert registered[0][2][0]["name"] == "opsbot"

            # 7. Discord HTTP 401 surfaces exact error detail in 502 response
            fail_register = True
            r_reg_fail = await client.post("/api/v1/interfaces/discord-app/register-commands")
            assert r_reg_fail.status == 502
            fail_body = await r_reg_fail.json()
            assert fail_body["ok"] is False
            assert "401" in fail_body["error"]
            fail_register = False

            # 8. Store bot token via env_updates into .env + ${DISCORD_BOT_TOKEN} placeholder
            r_env = await client.put(
                "/api/v1/interfaces/discord-app",
                json={
                    "bot_token": "${TEST_DISCORD_BOT_TOKEN}",
                    "env_updates": {"TEST_DISCORD_BOT_TOKEN": "env-stored-token"},
                },
            )
            assert r_env.status == 200
            env_body = await r_env.json()
            assert env_body["config"]["bot_token"] == "${TEST_DISCORD_BOT_TOKEN}"
            assert bridge.config.interfaces.discord_app.bot_token == "env-stored-token"
            assert "TEST_DISCORD_BOT_TOKEN=env-stored-token" in (tmp_path / ".env").read_text(
                encoding="utf-8"
            )

            # 9. Non-admin (operator) is forbidden (403) when auth_mode=remote
            from edbridge.core.auth import Role

            op = await bridge.auth.create_user("op_user", "secretpass123", role=Role.OPERATOR)
            op_session = await bridge.auth.create_session(op.user_id)
            bridge.config.interfaces.http.auth_mode = "remote"
            r_forb = await client.get(
                "/api/v1/interfaces/discord-app",
                cookies={"edbridge_session": op_session},
            )
            assert r_forb.status == 403
            r_forb_reg = await client.post(
                "/api/v1/interfaces/discord-app/register-commands",
                cookies={"edbridge_session": op_session},
            )
            assert r_forb_reg.status == 403
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_discord_rbac_mapped_roles_hot_reload_and_deferred_gateway_ack() -> None:
    """Verify allow_all_routes_for_roles requires a mapped role, live reload, and deferred ACK."""
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        interfaces=InterfacesConfig(
            discord_app=DiscordAppInterfaceConfig(
                enabled=True,
                mode="gateway",
                application_id="app-defer",
                bot_token="tok-defer",
                admin_role_ids=["r-admin"],
                role_routes={"r-mapped": ["route_a"]},
                allow_all_routes_for_roles=True,
            )
        ),
        routes={
            "route_a": RouteEntryConfig(mode="manual", formatter="default"),
            "route_b": RouteEntryConfig(mode="manual", formatter="default"),
        },
    )
    bridge = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        # Live handler (no frozen config) tracks BridgeApp reloads
        handler = DiscordInteractionHandler(bridge)

        # Unmapped user is DENIED even when allow_all_routes_for_roles=True
        assert handler.is_route_allowed([], "route_a") is False
        assert handler.is_route_allowed(["r-stranger"], "route_a") is False
        assert handler.allowed_routes(["r-stranger"]) == []

        # Mapped role gets all routes, but CANNOT list/fire admin timers
        assert handler.is_route_allowed(["r-mapped"], "route_b") is True
        timer_resp = await handler.handle(
            {
                "type": 2,
                "member": {"roles": ["r-mapped"], "user": {"id": "u1", "username": "ops"}},
                "data": {"name": "edbridge", "options": [{"type": 1, "name": "timers"}]},
            }
        )
        assert "requires an authorized admin Discord role" in timer_resp["data"]["content"]

        # Hot-reload updates RBAC immediately without restarting Gateway handler
        new_cfg = bridge.config.model_copy(deep=True)
        new_cfg.interfaces.discord_app.allow_all_routes_for_roles = False
        new_cfg.interfaces.discord_app.role_routes = {"r-new": ["route_b"]}
        await bridge.reload(new_cfg)
        assert handler.is_route_allowed(["r-mapped"], "route_b") is False
        assert handler.is_route_allowed(["r-new"], "route_b") is True

        # Deferred ACK + webhook follow-up edit for button clicks in Gateway mode
        ack_calls: list[dict[str, Any]] = []
        edit_calls: list[dict[str, Any]] = []
        edit_done = asyncio.Event()
        mock_discord = web.Application()

        async def handle_ack(request: web.Request) -> web.Response:
            ack_calls.append(await request.json())
            return web.Response(status=204)

        async def handle_edit(request: web.Request) -> web.Response:
            edit_calls.append(await request.json())
            edit_done.set()
            return web.json_response({"id": "orig"})

        mock_discord.router.add_post("/api/v10/interactions/{iid}/{tok}/callback", handle_ack)
        mock_discord.router.add_patch(
            "/api/v10/webhooks/{aid}/{tok}/messages/@original", handle_edit
        )

        async with TestServer(mock_discord) as srv, aiohttp.ClientSession() as session:
            gw_cfg = bridge.config.interfaces.discord_app.model_copy(
                update={"api_base_url": str(srv.make_url("/api/v10"))}
            )
            gw = DiscordGatewayClient(
                gw_cfg,
                handler,
                session,
                network_policy=OutboundNetworkPolicy(allow_private_networks=True),
            )
            await gw._dispatch_interaction(
                {
                    "id": "inter-btn-1",
                    "token": "tok-btn-1",
                    "application_id": "app-defer",
                    "type": 3,
                    "member": {"roles": ["r-new"], "user": {"id": "u3", "username": "eve"}},
                    "data": {"custom_id": "edb:trigger:route_b#2"},
                }
            )
            await asyncio.wait_for(edit_done.wait(), timeout=5.0)

        assert len(ack_calls) == 1
        assert ack_calls[0] == {"type": 5, "data": {"flags": 64}}
        assert len(edit_calls) == 1
        assert "Route Triggered: route_b" in edit_calls[0]["embeds"][0]["title"]
    finally:
        await bridge.shutdown()
