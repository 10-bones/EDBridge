"""Tests for the built-in Slack Incoming Webhook Core plugin."""

from __future__ import annotations

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.events import MessageField, MessageMedia, OutboundMessage
from edbridge.core.registry import PluginRegistry
from edbridge.plugins.slack import SlackPlugin, SlackWebhookSink, build_slack_payload


def test_build_slack_payload_block_kit_color_and_sanitization() -> None:
    msg = OutboundMessage(
        title="Deploy Completed",
        description="Build **v3.4.0** *succeeded* with [release notes](https://example.com/r).",
        fields=[
            MessageField(name="Service", value="edbridge", inline=True),
            MessageField(name="Duration", value="14s", inline=True),
            MessageField(name="\u200b", value="   "),  # blank spacer skipped
        ],
        media=[
            MessageMedia(url="javascript:alert(1)", alt_text="bad", kind="image"),
            MessageMedia(url="https://example.com/ok.png", alt_text="graph", kind="image"),
        ],
        tags=["prod", "release"],
        severity="success",
        color=0x3FB950,
        url="https://example.com/run/42",
        footer="ED-Bridge CI",
    )
    payload = build_slack_payload(msg)
    assert "Deploy Completed" in payload["text"]
    assert "blocks" not in payload
    assert len(payload["attachments"]) == 1
    att = payload["attachments"][0]
    assert att["color"] == "#3fb950"
    blocks = att["blocks"]
    assert blocks[0]["type"] == "header"
    assert blocks[0]["text"]["text"] == "Deploy Completed"
    # Bold converted to Slack *bold*, italic to _italic_, link to <url|label>
    body_text = blocks[1]["text"]["text"]
    assert "*v3.4.0*" in body_text
    assert "_succeeded_" in body_text
    assert "<https://example.com/r|release notes>" in body_text
    # Action link context block present
    assert any(
        b["type"] == "context" and "<https://example.com/run/42|Deploy Completed>" in str(b)
        for b in blocks
    )
    # Only the two non-blank fields kept
    field_block = next(b for b in blocks if b["type"] == "section" and "fields" in b)
    assert len(field_block["fields"]) == 2
    # Unsafe javascript: image URL skipped in favor of https:// image
    img_block = next(b for b in blocks if b["type"] == "image")
    assert img_block["image_url"] == "https://example.com/ok.png"
    assert img_block["alt_text"] == "graph"
    # Footer + tags context block
    assert "ED-Bridge CI" in blocks[-1]["elements"][0]["text"]
    assert "`prod`" in blocks[-1]["elements"][0]["text"]


def test_build_slack_payload_without_attachments_and_long_text_chunking() -> None:
    msg = OutboundMessage(
        title="H" * 200,
        description="\n".join([f"line {i} " + ("x" * 90) for i in range(60)]),
        fields=[MessageField(name=f"F{i}", value=f"V{i}") for i in range(25)],
        url="javascript:evil()",
        severity="error",
    )
    payload = build_slack_payload(
        msg, {"use_attachments": False, "username": "BridgeBot", "icon_emoji": ":bell:"}
    )
    assert "attachments" not in payload
    assert payload["username"] == "BridgeBot"
    assert payload["icon_emoji"] == ":bell:"
    blocks = payload["blocks"]
    assert len(blocks) <= 50
    assert len(blocks[0]["text"]["text"]) == 150
    assert all(
        len(b["text"]["text"]) <= 3000
        for b in blocks
        if b["type"] == "section" and "text" in b
    )
    assert not any("javascript:" in str(b) for b in blocks)
    field_sections = [b for b in blocks if b["type"] == "section" and "fields" in b]
    assert len(field_sections) == 2
    assert len(field_sections[0]["fields"]) == 10
    assert len(field_sections[1]["fields"]) == 10


def test_slack_plugin_manifest_schema_and_url_matching() -> None:
    plugin = SlackPlugin()
    assert plugin.plugin_id == "slack"
    assert "slack.webhook" in plugin.manifest.provides.sinks
    fmt = plugin.manifest.destination_formats["slack.webhook"]
    assert fmt.markup == "slack_mrkdwn"
    assert fmt.supports_update is False
    schema = plugin.config_schemas()["destinations"]["slack.webhook"]
    assert schema["properties"]["webhook_url"]["format"] == "password"

    hit = plugin.match_analyzed_target(
        {"host": "hooks.slack.com", "path": "/services/T00/B00/XXX"}
    )
    assert hit is not None
    assert hit["type"] == "slack.webhook"
    assert hit["confidence"] == "high"
    assert plugin.match_analyzed_target({"host": "example.com", "path": "/services/123"}) is None


@pytest.mark.asyncio
async def test_slack_sink_delivery_rate_limit_validation_and_uncertain() -> None:
    captured: list[dict] = []
    mode = {"status": 200, "body": "ok", "headers": {}, "disconnect": False}

    async def handler(request: web.Request) -> web.Response:
        captured.append(await request.json())
        if mode["disconnect"]:
            if request.transport is not None:
                request.transport.close()
            raise aiohttp.ServerDisconnectedError("dropped")
        return web.Response(
            status=mode["status"], text=mode["body"], headers=mode["headers"]
        )

    app = web.Application()
    app.router.add_post("/services/T/B/S", handler)
    policy = OutboundNetworkPolicy(allow_private=True)

    async with TestServer(app) as server:
        url = str(server.make_url("/services/T/B/S"))
        async with aiohttp.ClientSession() as session:
            sink = SlackWebhookSink(session, network_policy=policy)

            # Missing / invalid scheme rejected cleanly
            bad_missing = await sink.send(
                OutboundMessage(title="T"), destination_id="d1", settings={}
            )
            assert bad_missing.success is False
            bad_scheme = await sink.send(
                OutboundMessage(title="T"),
                destination_id="d1",
                settings={"webhook_url": "file:///etc/passwd"},
            )
            assert bad_scheme.success is False

            # Successful delivery
            ok = await sink.send(
                OutboundMessage(title="Hello Slack", description="World"),
                destination_id="d1",
                settings={"webhook_url": url},
            )
            assert ok.success is True
            assert ok.disposition == "accepted"
            assert captured[-1]["text"] == "Hello Slack\nWorld"

            # Rate limit 429 parses Retry-After and sets retry_queued
            mode["status"] = 429
            mode["body"] = "rate_limited"
            mode["headers"] = {"Retry-After": "12"}
            rl = await sink.send(
                OutboundMessage(title="RL"),
                destination_id="d1",
                settings={"webhook_url": url},
            )
            assert rl.success is False
            assert rl.disposition == "retry_queued"
            assert rl.retry_after_seconds == 12.0

            # HTTP 400 surfaces status & body without leaking webhook URL
            mode["status"] = 400
            mode["body"] = "invalid_blocks"
            mode["headers"] = {}
            err400 = await sink.send(
                OutboundMessage(title="Bad"),
                destination_id="d1",
                settings={"webhook_url": url},
            )
            assert err400.success is False
            assert "400" in (err400.error or "")
            assert url not in (err400.error or "")

            # Dropped connection after POST returns uncertain disposition
            mode["disconnect"] = True
            unc = await sink.send(
                OutboundMessage(title="Drop"),
                destination_id="d1",
                settings={"webhook_url": url},
            )
            assert unc.success is False
            assert unc.disposition == "uncertain"

    # Also verify registry hook works cleanly
    reg = PluginRegistry()
    plugin = SlackPlugin()
    plugin._sink = SlackWebhookSink(None)  # type: ignore[arg-type]
    plugin.register(reg)
    assert "slack.webhook" in reg.sinks
