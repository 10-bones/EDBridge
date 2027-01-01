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


def test_slack_mrkdwn_injection_escaping_block_budget_and_url_redaction() -> None:
    from edbridge.core.pipeline_helpers import _sanitize_error_text

    # 1) Special mentions, raw Slack link spoofing, and javascript: links are neutralized
    msg = OutboundMessage(
        title="Deploy <!channel>",
        description=(
            "Ping <!here> & <@U12345> <https://evil.test|Click Me> "
            "[ok|pipe](https://good.test/a) [xss](javascript:alert(1))"
        ),
        fields=[
            MessageField(name="Owner <!everyone>", value="<https://evil.test|spoof> & raw"),
        ],
        media=[
            MessageMedia(
                url="https://example.com/" + ("a" * 3050) + ".png",
                alt_text="too-long",
                kind="image",
            ),
        ],
        tags=["<!here>", "a&b"],
        footer="Footer <!channel> <@U999>",
    )
    payload = build_slack_payload(msg)
    blocks = payload["attachments"][0]["blocks"]
    mrkdwn_texts: list[str] = []
    for b in blocks:
        if isinstance(b.get("text"), dict) and b["text"].get("type") == "mrkdwn":
            mrkdwn_texts.append(b["text"]["text"])
        for fld in b.get("fields", []):
            if fld.get("type") == "mrkdwn":
                mrkdwn_texts.append(fld["text"])
        for el in b.get("elements", []):
            if el.get("type") == "mrkdwn":
                mrkdwn_texts.append(el["text"])
    serialized = "\n".join(mrkdwn_texts)
    assert "<!here>" not in serialized
    assert "<!channel>" not in serialized
    assert "<!everyone>" not in serialized
    assert "<@U12345>" not in serialized
    assert "<@U999>" not in serialized
    assert "<https://evil.test|Click Me>" not in serialized
    assert "&lt;!here&gt;" in serialized
    assert "<https://good.test/a|ok¦pipe>" in serialized
    assert "javascript:" not in serialized
    # Oversized >3000-char image URL skipped
    assert not any(b.get("type") == "image" for b in blocks)

    # 2) Total Block Kit character budget stays bounded (<= 40_000 chars)
    huge = OutboundMessage(
        title="Huge",
        description="A" * 60_000,
        fields=[MessageField(name=f"K{i}", value="B" * 1800) for i in range(20)],
    )
    huge_payload = build_slack_payload(huge, {"use_attachments": False})
    total_chars = 0
    for b in huge_payload["blocks"]:
        if "text" in b and isinstance(b["text"], dict):
            total_chars += len(b["text"].get("text", ""))
        for fld in b.get("fields", []):
            total_chars += len(fld.get("text", ""))
        for el in b.get("elements", []):
            total_chars += len(el.get("text", ""))
    assert total_chars <= 40_000

    # 3) Exact host matching rejects lookalike subdomains
    plugin = SlackPlugin()
    assert (
        plugin.match_analyzed_target(
            {"host": "evil-hooks.slack.com", "path": "/services/T0/B0/X0"}
        )
        is None
    )

    # 4) Slack webhook secret path redacted in error messages
    sanitized = _sanitize_error_text(
        "POST https://hooks.slack.com/services/T0001/B0002/SuperSecretTokenXYZ failed"
    )
    assert "SuperSecretTokenXYZ" not in sanitized
    assert "/services/T0001/B0002/<redacted>" in sanitized


@pytest.mark.asyncio
async def test_slack_retry_after_bounds_and_client_os_error_uncertain() -> None:
    from unittest.mock import patch

    mode = {"headers": {"Retry-After": "inf"}}

    async def handler(_request: web.Request) -> web.Response:
        return web.Response(status=429, text="rate_limited", headers=mode["headers"])

    app = web.Application()
    app.router.add_post("/services/T/B/S", handler)
    policy = OutboundNetworkPolicy(allow_private=True)

    async with TestServer(app) as server:
        url = str(server.make_url("/services/T/B/S"))
        async with aiohttp.ClientSession() as session:
            sink = SlackWebhookSink(session, network_policy=policy)

            # Non-finite Retry-After is ignored
            r_inf = await sink.send(
                OutboundMessage(title="Inf"), destination_id="d1", settings={"webhook_url": url}
            )
            assert r_inf.retry_after_seconds is None

            # Huge Retry-After is clamped to 86400s
            mode["headers"] = {"Retry-After": "999999999"}
            r_huge = await sink.send(
                OutboundMessage(title="Huge"), destination_id="d1", settings={"webhook_url": url}
            )
            assert r_huge.retry_after_seconds == 86_400.0

            # ClientOSError mid-flight is classified as uncertain (not safe retry)
            with patch.object(
                aiohttp.ClientSession, "request", side_effect=aiohttp.ClientOSError("reset")
            ):
                r_os = await sink.send(
                    OutboundMessage(title="Reset"),
                    destination_id="d1",
                    settings={"webhook_url": url},
                )
            assert r_os.success is False
            assert r_os.disposition == "uncertain"
