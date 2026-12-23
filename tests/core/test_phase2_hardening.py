"""Regression tests for Phase 2 hardening: SSRF network policy (D1), Studio UI
decoupling (D2), bounded EventBus concurrency (D3), and strict CloudEvents/Standard
Webhooks interop (D4).
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from edbridge_elite.pack.server.plugins.elite_dangerous import EliteDangerousPlugin
from edbridge_elite.pack.server.plugins.inara import InaraPlugin
from edbridge_elite.pack.server.plugins.raven_colonial import RavenColonialPlugin

from edbridge.core.app import BridgeApp
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    PluginEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.events import InternalEvent
from edbridge.core.net import NetworkPolicyError, safe_request, validate_outbound_url
from edbridge.core.security import (
    build_standard_webhook_headers,
    compute_standard_webhook_signature,
    decode_standard_webhook_secret,
    encode_standard_webhook_secret,
)
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.discord import DiscordPlugin

# --- D1: Outbound SSRF & Network Security Policy ---


@pytest.mark.asyncio
async def test_outbound_network_policy_blocks_metadata_private_and_bad_schemes() -> None:
    local_pol = OutboundNetworkPolicy(allow_private_networks=True)
    remote_pol = OutboundNetworkPolicy(allow_private_networks=False)

    # Cloud metadata & link-local always blocked even in local mode
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[fe80::1]/",
        "http://0.0.0.0:8765/",
        "file:///etc/passwd",
        "ftp://example.com/data",
    ):
        with pytest.raises(NetworkPolicyError):
            await validate_outbound_url(bad, local_pol, resolve_dns=False)

    # Local mode permits loopback & RFC1918; remote mode blocks them
    assert await validate_outbound_url("http://127.0.0.1:8765/api", local_pol, resolve_dns=False)
    assert await validate_outbound_url("http://192.168.1.50/hook", local_pol, resolve_dns=False)
    for internal in (
        "http://127.0.0.1:8765/api",
        "http://localhost:8765/api",
        "http://10.0.0.5/hook",
        "http://172.16.0.9/hook",
        "http://192.168.1.50/hook",
        "http://100.64.0.1/hook",
    ):
        with pytest.raises(NetworkPolicyError):
            await validate_outbound_url(internal, remote_pol, resolve_dns=False)

    # Explicit CIDR & wildcard allowlists override remote private block; blocklist wins
    allow_pol = OutboundNetworkPolicy(
        allow_private_networks=False,
        allowed_hosts=["10.20.0.0/16", "*.internal.squad.org"],
        blocked_hosts=["10.20.99.99/32", "evil.internal.squad.org"],
        require_https_for_remote=True,
    )
    assert await validate_outbound_url(
        "https://10.20.1.5/ntfy", allow_pol, resolve_dns=False
    )
    assert await validate_outbound_url(
        "https://hooks.internal.squad.org/post", allow_pol, resolve_dns=False
    )
    with pytest.raises(NetworkPolicyError):
        await validate_outbound_url("https://10.20.99.99/ntfy", allow_pol, resolve_dns=False)
    with pytest.raises(NetworkPolicyError):
        await validate_outbound_url(
            "https://evil.internal.squad.org/post", allow_pol, resolve_dns=False
        )
    with pytest.raises(NetworkPolicyError, match="HTTPS is required"):
        await validate_outbound_url("http://93.184.216.34/api", allow_pol, resolve_dns=False)

    # BridgeConfig.effective_network_policy() follows auth_mode automatically
    cfg_local = BridgeConfig(
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local"))
    )
    cfg_remote = BridgeConfig(
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote"))
    )
    assert cfg_local.effective_network_policy().allow_private_networks is True
    assert cfg_remote.effective_network_policy().allow_private_networks is False


@pytest.mark.asyncio
async def test_safe_request_blocks_ssrf_redirect_and_strips_cross_origin_auth() -> None:
    seen_headers: dict[str, str] = {}

    async def handle_evil_redirect(_req: web.Request) -> web.Response:
        raise web.HTTPFound(location="http://169.254.169.254/latest/meta-data/")

    async def handle_ok_redirect(req: web.Request) -> web.Response:
        # Redirect to same host/port different path vs different origin
        target = req.query.get("to", "/final")
        raise web.HTTPFound(location=target)

    async def handle_final(req: web.Request) -> web.Response:
        seen_headers.clear()
        seen_headers.update({k.lower(): v for k, v in req.headers.items()})
        return web.json_response({"ok": True})

    srv1 = web.Application()
    srv1.router.add_get("/ssrf", handle_evil_redirect)
    srv1.router.add_get("/redir", handle_ok_redirect)
    srv2 = web.Application()
    srv2.router.add_get("/final", handle_final)

    pol = OutboundNetworkPolicy(allow_private_networks=True)
    async with (
        TestServer(srv1) as ts1,
        TestServer(srv2) as ts2,
        aiohttp.ClientSession() as session,
    ):
        # Redirect into AWS/GCP metadata IP must be blocked before fetching
        with pytest.raises(NetworkPolicyError, match="169.254.169.254"):
            async with safe_request(session, "GET", str(ts1.make_url("/ssrf")), policy=pol):
                pass

        # Cross-origin redirect strips Authorization header
        dest_url = str(ts2.make_url("/final"))
        async with safe_request(
            session,
            "GET",
            str(ts1.make_url(f"/redir?to={dest_url}")),
            policy=pol,
            headers={"Authorization": "Bearer top-secret"},
        ) as resp:
            assert resp.status == 200
            assert "authorization" not in seen_headers


# --- D2: Declarative Web Studio UI Decoupling ---


@pytest.mark.asyncio
async def test_studio_ui_catalog_is_driven_by_enabled_plugin_manifests() -> None:
    # 1. With domain plugins enabled, their Studio UI contributions appear
    cfg_on = BridgeConfig(app=AppSettings(database_path=":memory:"))
    app_on = BridgeApp(
        cfg_on,
        plugins=[EliteDangerousPlugin(), RavenColonialPlugin(), InaraPlugin(), DiscordPlugin()],
    )
    await app_on.startup(start_sources=False, start_interfaces=False)
    try:
        ui = app_on.get_schema_catalog()["studio_ui"]
        assert any(t["tab_id"] == "builds" for t in ui["tabs"])
        setup_keys = {f["key"] for f in ui["setup_fields"]}
        assert {"cmdr_name", "rc_api_key", "discord_webhook"}.issubset(setup_keys)
        assert any(a["action"] == "detect_journal_dir" for a in ui["target_actions"])
        assert len(ui["template_presets"]) >= 3
        assert any(r["action"] == "replay_recent" for r in ui["sample_replays"])
        assert len(ui["post_setup_hints"]) >= 1
    finally:
        await app_on.shutdown()

    # 2. With ED/RC/Inara disabled, Studio UI stays completely domain-neutral
    cfg_off = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        plugins={
            "elite_dangerous": PluginEntryConfig(enabled=False),
            "raven_colonial": PluginEntryConfig(enabled=False),
            "inara": PluginEntryConfig(enabled=False),
        },
    )
    app_off = BridgeApp(
        cfg_off,
        plugins=[EliteDangerousPlugin(), RavenColonialPlugin(), InaraPlugin(), DiscordPlugin()],
    )
    await app_off.startup(start_sources=False, start_interfaces=False)
    try:
        ui = app_off.get_schema_catalog()["studio_ui"]
        assert ui["tabs"] == []
        assert [f["key"] for f in ui["setup_fields"]] == ["discord_webhook"]
        assert ui["target_actions"] == []
        assert ui["template_presets"] == []
        assert ui["sample_replays"] == []
        assert ui["post_setup_hints"] == []
    finally:
        await app_off.shutdown()


# --- D3: Bounded EventBus Concurrency & Handler Timeouts ---


@pytest.mark.asyncio
async def test_eventbus_bounded_concurrency_and_timeout_isolation() -> None:
    bus = EventBus(max_concurrency=2, handler_timeout_seconds=0.15)
    await bus.start()

    active = 0
    max_active = 0
    completed: list[str] = []

    async def slow_ok(ev: InternalEvent) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        completed.append(f"ok:{ev.event_id}")
        active -= 1

    async def hung_handler(_ev: InternalEvent) -> None:
        await asyncio.sleep(2.0)

    bus.subscribe("work.*", slow_ok, owner_id="sub_a")
    bus.subscribe("work.*", slow_ok, owner_id="sub_b")
    bus.subscribe("work.*", slow_ok, owner_id="sub_c")
    bus.subscribe("hang.*", hung_handler, owner_id="sub_hang")

    try:
        t0 = time.monotonic()
        await bus.publish(InternalEvent(event_type="work.job", source_id="test", data={}))
        await bus.publish(InternalEvent(event_type="hang.job", source_id="test", data={}))
        await bus.drain()
        elapsed = time.monotonic() - t0

        assert len(completed) == 3
        assert max_active <= 2
        assert bus.timeout_count == 1
        assert elapsed < 1.0  # Timeout prevented 2.0s stall
    finally:
        await bus.stop()


# --- D4: Strict CloudEvents 1.0 & Standard Webhooks v1 Interop ---


@pytest.mark.asyncio
async def test_strict_cloudevents_primitives_data_base64_and_whsec_secrets() -> None:
    # 1. Primitive CloudEvents extension attributes & round-trip
    orig = InternalEvent(
        event_id="ev-strict-1",
        event_type="sensor.temp",
        source_id="probe.1",
        target_id="rack_a",
        traits={"status": {"state": "ok"}, "location": {"name": "DC-1"}},
        data={"celsius": 23.5},
    )
    ce = orig.to_cloudevent()
    assert isinstance(ce["edbridgetraits"], str)  # Strict CE 1.0 primitive string
    restored = InternalEvent.from_cloudevent(ce)
    assert restored.traits == orig.traits
    assert restored.data == {"celsius": 23.5}

    # 2. CloudEvents data_base64 decoding + custom primitive extensions
    b64_payload = base64.b64encode(json.dumps({"temp": 42}).encode("utf-8")).decode("ascii")
    from_b64 = InternalEvent.from_cloudevent(
        {
            "specversion": "1.0",
            "id": "ev-b64-1",
            "source": "iot.gateway",
            "type": "sensor.b64",
            "datacontenttype": "application/json",
            "data_base64": b64_payload,
            "traceid": "abc-123",
        }
    )
    assert from_b64.data == {"temp": 42}
    assert from_b64.metadata["cloudevents_extensions"]["traceid"] == "abc-123"

    # 3. Standard Webhooks whsec_<base64> secret & Binary Mode HTTP round-trip
    raw_hex = "11" * 32
    whsec = encode_standard_webhook_secret(raw_hex)
    assert whsec.startswith("whsec_")
    assert decode_standard_webhook_secret(whsec) == bytes.fromhex(raw_hex)
    assert compute_standard_webhook_signature(whsec, "msg_1", "1700000000", b"{}") == (
        compute_standard_webhook_signature(raw_hex, "msg_1", "1700000000", b"{}")
    )

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", require_signed_bus=True),
        targets={
            "ce_t": TargetEntryConfig(
                plugin="core.cloudevents",
                settings={"ingest_token": "tok-ce"},
            )
        },
    )
    app = BridgeApp(cfg, plugins=[])
    received: list[InternalEvent] = []
    await app.startup(start_sources=True, start_interfaces=False)
    app.bus.subscribe("sensor.*", lambda ev: _append(received, ev), owner_id="test")
    web_app = create_web_app(app, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            hs_resp = await client.post(
                "/api/v1/ingest/handshake",
                json={"source": "core.cloudevents"},
                headers={"Authorization": "Bearer tok-ce"},
            )
            assert hs_resp.status == 200
            hs = await hs_resp.json()
            assert hs["webhook_secret"].startswith("whsec_")

            ce_headers, ce_body = orig.to_cloudevent_headers()
            ce_headers["ce-traceid"] = "trace-99"
            # Sign using the whsec_ secret + test space-delimited rotated signature header
            sw_headers = build_standard_webhook_headers(
                hs["session_id"], hs["webhook_secret"], ce_body
            )
            sw_headers["webhook-signature"] = (
                f"v1,invalidoldsig== {sw_headers['webhook-signature']}"
            )

            r = await client.post(
                "/api/v1/ingest/events",
                data=ce_body,
                headers={**ce_headers, **sw_headers},
            )
            assert r.status == 200, await r.text()
            await app.bus.drain()
            assert len(received) == 1
            assert received[0].traits == orig.traits
            assert received[0].metadata["cloudevents_extensions"]["traceid"] == "trace-99"
    finally:
        await app.shutdown()


async def _append(items: list[InternalEvent], ev: InternalEvent) -> None:
    items.append(ev)
