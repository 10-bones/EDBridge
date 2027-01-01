"""Tests for the built-in Gotify localhost/self-hosted push Core plugin."""

from __future__ import annotations

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.events import MessageField, MessageMedia, OutboundMessage
from edbridge.core.registry import PluginRegistry
from edbridge.plugins.gotify import GotifyPlugin, GotifySink, build_gotify_payload


def test_build_gotify_payload_markdown_priority_and_safe_urls() -> None:
    msg = OutboundMessage(
        title="Build Green",
        description="All **387** tests passed.",
        fields=[
            MessageField(name="Branch", value="main"),
            MessageField(name="\u200b", value="   "),
        ],
        media=[
            MessageMedia(url="javascript:alert(1)", alt_text="bad", kind="image"),
            MessageMedia(url="http://127.0.0.1:8080/chart.png", alt_text="chart", kind="image"),
        ],
        tags=["ci", "local"],
        severity="error",
        url="http://127.0.0.1:8765/deliveries",
        footer="ED-Bridge Local",
    )
    payload = build_gotify_payload(msg)
    assert payload["title"] == "Build Green"
    assert payload["priority"] == 9
    assert "**Branch:** main" in payload["message"]
    assert "`ci`" in payload["message"]
    assert "— ED-Bridge Local" in payload["message"]
    assert payload["extras"]["client::display"]["contentType"] == "text/markdown"
    assert (
        payload["extras"]["client::notification"]["click"]["url"]
        == "http://127.0.0.1:8765/deliveries"
    )
    assert (
        payload["extras"]["client::notification"]["bigImageUrl"]
        == "http://127.0.0.1:8080/chart.png"
    )

    # Priority override clamped cleanly to 0..10 and plain content_type honored
    over = build_gotify_payload(msg, {"priority": "99", "content_type": "text/plain"})
    assert over["priority"] == 10
    assert over["extras"]["client::display"]["contentType"] == "text/plain"
    low = build_gotify_payload(
        OutboundMessage(title="T", url="javascript:bad()"), {"priority": "-3"}
    )
    assert low["priority"] == 0
    assert "client::notification" not in low["extras"]


def test_gotify_plugin_manifest_schema_and_url_matching() -> None:
    plugin = GotifyPlugin()
    assert plugin.plugin_id == "gotify"
    assert "gotify.push" in plugin.manifest.provides.sinks
    schema = plugin.config_schemas()["destinations"]["gotify.push"]
    assert schema["properties"]["app_token"]["format"] == "password"
    assert schema["properties"]["server_url"]["default"] == "http://127.0.0.1:8080"

    hit = plugin.match_analyzed_target(
        {"host": "gotify.local", "origin": "http://gotify.local:8080"}
    )
    assert hit is not None
    assert hit["type"] == "gotify.push"
    assert hit["confidence"] == "high"
    assert plugin.match_analyzed_target({"host": "example.com", "body_preview": "hello"}) is None


@pytest.mark.asyncio
async def test_gotify_sink_send_probe_validation_and_uncertain() -> None:
    captured: list[tuple[str, dict]] = []
    mode = {"status": 200, "body": {"id": 42}, "disconnect": False}

    async def handle_message(request: web.Request) -> web.Response:
        if mode["disconnect"]:
            if request.transport is not None:
                request.transport.close()
            raise aiohttp.ServerDisconnectedError("dropped")
        captured.append((request.headers.get("X-Gotify-Key", ""), await request.json()))
        if mode["status"] >= 400:
            return web.Response(status=mode["status"], text="unauthorized")
        return web.json_response(mode["body"], status=mode["status"])

    async def handle_version(_request: web.Request) -> web.Response:
        return web.json_response({"version": "2.6.3"})

    app = web.Application()
    app.router.add_post("/message", handle_message)
    app.router.add_get("/version", handle_version)
    policy = OutboundNetworkPolicy(allow_private=True)

    async with TestServer(app) as server:
        origin = str(server.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as session:
            sink = GotifySink(session, network_policy=policy)

            # Missing token / invalid URL rejected cleanly
            no_tok = await sink.send(
                OutboundMessage(title="T"),
                destination_id="g1",
                settings={"server_url": origin},
            )
            assert no_tok.success is False
            bad_url = await sink.send(
                OutboundMessage(title="T"),
                destination_id="g1",
                settings={"server_url": "ftp://127.0.0.1:8080", "app_token": "abc"},
            )
            assert bad_url.success is False

            # Live localhost send succeeds and records external_message_id
            ok = await sink.send(
                OutboundMessage(title="Local Ping", description="Works!"),
                destination_id="g1",
                settings={"server_url": origin, "app_token": "secret-gotify-tok"},
            )
            assert ok.success is True
            assert ok.external_message_id == "42"
            assert ok.disposition == "accepted"
            assert captured[-1][0] == "secret-gotify-tok"
            assert captured[-1][1]["title"] == "Local Ping"

            # query_format_spec probes /version
            spec = await sink.query_format_spec({"server_url": origin})
            assert spec is not None
            assert "v2.6.3" in spec.display_name
            assert spec.source == "queried"

            # HTTP 401 surfaces status without leaking app_token
            mode["status"] = 401
            err401 = await sink.send(
                OutboundMessage(title="Bad"),
                destination_id="g1",
                settings={"server_url": origin, "app_token": "secret-gotify-tok"},
            )
            assert err401.success is False
            assert "401" in (err401.error or "")
            assert "secret-gotify-tok" not in (err401.error or "")

            # Dropped connection returns uncertain disposition
            mode["disconnect"] = True
            unc = await sink.send(
                OutboundMessage(title="Drop"),
                destination_id="g1",
                settings={"server_url": origin, "app_token": "secret-gotify-tok"},
            )
            assert unc.success is False
            assert unc.disposition == "uncertain"

    reg = PluginRegistry()
    plugin = GotifyPlugin()
    plugin._sink = GotifySink(None)  # type: ignore[arg-type]
    plugin.register(reg)
    assert "gotify.push" in reg.sinks


def test_gotify_plain_text_rendering_and_key_secret_protection() -> None:
    from edbridge.core.config_manager import MASK_SENTINEL, _is_sensitive_header_name, mask_secrets
    from edbridge.core.net import _SENSITIVE_REDIRECT_HEADERS
    from edbridge.core.pipeline_helpers import _sanitize_error_text

    # text/plain renders via render_plain() (no raw Markdown asterisks)
    msg = OutboundMessage(
        title="Plain Test",
        description="Deployed **v3.5.1** with [notes](https://example.org/n).",
        fields=[MessageField(name="Env", value="**prod**")],
        tags=["ops"],
        footer="ED-Bridge",
    )
    payload = build_gotify_payload(msg, {"content_type": "text/plain"})
    assert payload["extras"]["client::display"]["contentType"] == "text/plain"
    assert "**" not in payload["message"]
    assert "Env: prod" in payload["message"]
    assert "v3.5.1" in payload["message"]

    # X-Gotify-Key is protected across redirects, config masking, and error sanitization
    assert "x-gotify-key" in _SENSITIVE_REDIRECT_HEADERS
    assert _is_sensitive_header_name("X-Gotify-Key") is True
    masked = mask_secrets({"headers": {"X-Gotify-Key": "MySecretGotifyToken99"}})
    assert masked["headers"]["X-Gotify-Key"] == MASK_SENTINEL
    sanitized = _sanitize_error_text("header X-Gotify-Key=MySecretGotifyToken99 rejected")
    assert "MySecretGotifyToken99" not in sanitized


@pytest.mark.asyncio
async def test_gotify_url_hygiene_rate_limit_and_client_os_error_uncertain() -> None:
    from unittest.mock import patch

    mode = {"headers": {"Retry-After": "999999"}}

    async def handle_message(_request: web.Request) -> web.Response:
        return web.Response(status=429, text="slow down", headers=mode["headers"])

    app = web.Application()
    app.router.add_post("/message", handle_message)
    policy = OutboundNetworkPolicy(allow_private=True)

    async with TestServer(app) as server:
        origin = str(server.make_url("")).rstrip("/")
        async with aiohttp.ClientSession() as session:
            sink = GotifySink(session, network_policy=policy)

            # Query, fragment, and userinfo are rejected on server_url
            for bad in (
                f"{origin}?q=1",
                f"{origin}#frag",
                origin.replace("http://", "http://user:pass@"),
            ):
                res = await sink.send(
                    OutboundMessage(title="BadURL"),
                    destination_id="g1",
                    settings={"server_url": bad, "app_token": "tok"},
                )
                assert res.success is False
                assert "server_url" in (res.error or "")

            # 429 parses & clamps Retry-After
            r_rl = await sink.send(
                OutboundMessage(title="RL"),
                destination_id="g1",
                settings={"server_url": origin, "app_token": "tok"},
            )
            assert r_rl.success is False
            assert r_rl.disposition == "retry_queued"
            assert r_rl.retry_after_seconds == 86_400.0

            # Non-finite Retry-After is ignored
            mode["headers"] = {"Retry-After": "nan"}
            r_nan = await sink.send(
                OutboundMessage(title="NaN"),
                destination_id="g1",
                settings={"server_url": origin, "app_token": "tok"},
            )
            assert r_nan.retry_after_seconds is None

            # ClientOSError mid-flight is classified as uncertain
            with patch.object(
                aiohttp.ClientSession, "request", side_effect=aiohttp.ClientOSError("broken pipe")
            ):
                r_os = await sink.send(
                    OutboundMessage(title="OS"),
                    destination_id="g1",
                    settings={"server_url": origin, "app_token": "tok"},
                )
            assert r_os.success is False
            assert r_os.disposition == "uncertain"
