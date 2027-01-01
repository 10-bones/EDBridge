"""Slack Incoming Webhook destination plugin (Block Kit + plain-text fallback)."""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import urlparse

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_plain, render_slack
from edbridge.core.net import NetworkPolicyError, create_safe_session, safe_request
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry

_MAX_BLOCKS = 50
_MAX_HEADER_CHARS = 150
_MAX_SECTION_CHARS = 3000
_MAX_FIELD_TEXT_CHARS = 2000
_MAX_FIELDS_PER_SECTION = 10
_MAX_CONTEXT_CHARS = 2000
_MAX_FALLBACK_TEXT_CHARS = 3000
_MAX_SLACK_FIELDS = 20
_MAX_TOTAL_BLOCK_CHARS = 40_000
_MAX_IMAGE_URL_CHARS = 3000
_MAX_RETRY_AFTER_SECONDS = 86_400.0

_SEVERITY_COLORS = {
    "info": "#58a6ff",
    "success": "#3fb950",
    "warning": "#d29922",
    "error": "#f85149",
}


def _safe_http_url(raw: str | None) -> str | None:
    """Return *raw* stripped when it is a valid ``http`` or ``https`` URL, else ``None``."""
    val = str(raw or "").strip()
    if not val or any(ch in val for ch in (" ", "\r", "\n", "\t", "<", ">", "|")):
        return None
    try:
        parsed = urlparse(val)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return val


def _escape_slack_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_slack_label(text: str) -> str:
    return _escape_slack_mrkdwn(text).replace("|", "¦")


def _chunk_text(text: str, max_chars: int) -> list[str]:
    """Split *text* into chunks of at most *max_chars* characters on newline boundaries."""
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_chars)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_chars)
        if split_at <= 0:
            split_at = max_chars
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return [c for c in chunks if c]


def _resolve_color_hex(message: OutboundMessage) -> str:
    if message.color is not None:
        return f"#{int(message.color) & 0xFFFFFF:06x}"
    return _SEVERITY_COLORS.get(message.severity, _SEVERITY_COLORS["info"])


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return min(val, _MAX_RETRY_AFTER_SECONDS)


def build_slack_payload(
    message: OutboundMessage,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert an ``OutboundMessage`` into a Slack Incoming Webhook Block Kit payload."""
    cfg = settings or {}
    use_attachments = cfg.get("use_attachments", True)
    if isinstance(use_attachments, str):
        use_attachments = use_attachments.strip().lower() not in ("false", "0", "no", "off")
    else:
        use_attachments = bool(use_attachments)

    plain_body = render_plain(message.description).strip()
    fallback_parts = [p for p in (message.title.strip(), plain_body) if p]
    fallback_text = ("\n".join(fallback_parts) or "ED-Bridge notification")[
        :_MAX_FALLBACK_TEXT_CHARS
    ]

    blocks: list[dict[str, Any]] = []
    remaining_chars = _MAX_TOTAL_BLOCK_CHARS

    def _take_budget(text: str, cap: int) -> str:
        nonlocal remaining_chars
        if remaining_chars <= 0:
            return ""
        clipped = text[: min(cap, remaining_chars)]
        remaining_chars -= len(clipped)
        return clipped

    title = message.title.strip()
    if title:
        header_txt = _take_budget(title, _MAX_HEADER_CHARS)
        if header_txt:
            blocks.append(
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": header_txt,
                        "emoji": True,
                    },
                }
            )

    rendered_body = render_slack(message.description).strip()
    for chunk in _chunk_text(rendered_body, _MAX_SECTION_CHARS):
        if len(blocks) >= _MAX_BLOCKS - 2 or remaining_chars <= 0:
            break
        fitted = _take_budget(chunk, _MAX_SECTION_CHARS)
        if fitted:
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": fitted},
                }
            )

    safe_url = _safe_http_url(message.url)
    if safe_url and len(blocks) < _MAX_BLOCKS - 2 and remaining_chars > 0:
        link_label = _escape_slack_label(title[:80] or "Open link")
        link_md = f"<{safe_url.replace('&', '&amp;')}|{link_label}>"
        if len(link_md) <= remaining_chars:
            remaining_chars -= len(link_md)
            blocks.append(
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": link_md}],
                }
            )

    field_items: list[dict[str, Any]] = []
    for fld in message.fields[:_MAX_SLACK_FIELDS]:
        if remaining_chars <= 0:
            break
        name = fld.name.strip("\u200b ").strip()
        val = render_slack(fld.value).strip()
        if not name and not val:
            continue
        if name:
            safe_name = _escape_slack_mrkdwn(name[:150]).replace("*", "∗")
            txt = f"*{safe_name}*\n{val}" if val else f"*{safe_name}*"
        else:
            txt = val
        fitted = _take_budget(txt, _MAX_FIELD_TEXT_CHARS)
        if fitted:
            field_items.append({"type": "mrkdwn", "text": fitted})

    for idx in range(0, len(field_items), _MAX_FIELDS_PER_SECTION):
        if len(blocks) >= _MAX_BLOCKS - 1:
            break
        blocks.append(
            {
                "type": "section",
                "fields": field_items[idx : idx + _MAX_FIELDS_PER_SECTION],
            }
        )

    for media in message.media:
        if media.kind != "image":
            continue
        if len(blocks) >= _MAX_BLOCKS - 1:
            break
        img_url = _safe_http_url(media.url)
        if not img_url or len(img_url) > _MAX_IMAGE_URL_CHARS:
            continue
        alt = (media.alt_text.strip() or title or "image")[:2000]
        blocks.append(
            {
                "type": "image",
                "image_url": img_url,
                "alt_text": alt,
            }
        )
        break

    ctx_parts: list[str] = []
    if message.footer and message.footer.strip():
        ctx_parts.append(_escape_slack_mrkdwn(message.footer.strip()))
    if message.tags:
        tag_str = " ".join(
            f"`{_escape_slack_mrkdwn(t.strip()).replace('`', '')}`"
            for t in message.tags
            if t.strip()
        )
        if tag_str:
            ctx_parts.append(tag_str)
    if ctx_parts and len(blocks) < _MAX_BLOCKS and remaining_chars > 0:
        ctx_txt = _take_budget(" • ".join(ctx_parts), _MAX_CONTEXT_CHARS)
        if ctx_txt:
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": ctx_txt,
                        }
                    ],
                }
            )

    payload: dict[str, Any] = {"text": fallback_text}
    if blocks:
        if use_attachments:
            payload["attachments"] = [
                {
                    "color": _resolve_color_hex(message),
                    "fallback": fallback_text,
                    "blocks": blocks[:_MAX_BLOCKS],
                }
            ]
        else:
            payload["blocks"] = blocks[:_MAX_BLOCKS]

    username = str(cfg.get("username") or "").strip()
    if username:
        payload["username"] = username[:80]
    icon_emoji = str(cfg.get("icon_emoji") or "").strip()
    if icon_emoji:
        payload["icon_emoji"] = icon_emoji[:64]
    return payload


class SlackWebhookSink(EventSink):
    """POSTs Block Kit messages to a Slack Incoming Webhook URL."""

    def __init__(
        self, session: aiohttp.ClientSession, network_policy: Any = None
    ) -> None:
        self._session = session
        self._network_policy = network_policy

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        _ = events
        url = str(settings.get("webhook_url") or "").strip()
        if not url:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Slack webhook_url is required",
                operation="create",
            )
        if _safe_http_url(url) is None:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Slack webhook_url must be a valid http(s) URL",
                operation="create",
            )

        payload = build_slack_payload(message, settings)
        try:
            async with safe_request(
                self._session,
                "POST",
                url,
                policy=self._network_policy,
                allow_redirects=False,
                json=payload,
                headers={"Content-Type": "application/json"},
            ) as resp:
                if resp.status == 429:
                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"Slack HTTP 429 rate limited: {text[:200]}",
                        retry_after_seconds=retry_after,
                        disposition="retry_queued",
                        operation="create",
                    )
                if resp.status >= 400:
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"Slack HTTP {resp.status}: {text[:200]}",
                        operation="create",
                    )
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    disposition="accepted",
                    operation="create",
                )
        except (NetworkPolicyError, aiohttp.ClientConnectorError) as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=str(exc),
                operation="create",
            )
        except (TimeoutError, aiohttp.ClientError) as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Slack POST outcome unknown (connection interrupted): {exc}",
                disposition="uncertain",
                operation="create",
            )
        except Exception as exc:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=str(exc),
                operation="create",
            )


class SlackPlugin(BridgePlugin):
    """Provides the ``slack.webhook`` Incoming Webhook destination sink."""

    plugin_id = "slack"
    version = "0.1.0"
    description = "Slack Incoming Webhook destination sink (Block Kit + plain-text fallback)"
    manifest = PluginManifest(
        plugin_id="slack",
        name="Slack (Incoming Webhooks)",
        version="0.1.0",
        description=(
            "Posts formatted Slack Block Kit notifications with colored severity sidebars, "
            "structured fields, images, and plain-text fallbacks via Incoming Webhooks."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://api.slack.com/messaging/webhooks",
        tags=["destination", "messaging", "slack", "webhook"],
        group="servers_messaging",
        provides=PluginProvides(sinks=["slack.webhook"]),
        destination_formats={
            "slack.webhook": DestinationFormatSpec(
                display_name="Slack Incoming Webhook (Block Kit)",
                markup="slack_mrkdwn",
                preview_style="embed",
                max_title_chars=_MAX_HEADER_CHARS,
                max_body_chars=_MAX_SECTION_CHARS,
                max_total_chars=40000,
                recommended_body_chars=1500,
                max_fields=_MAX_SLACK_FIELDS,
                max_field_name_chars=150,
                max_field_value_chars=1850,
                max_footer_chars=_MAX_CONTEXT_CHARS,
                supports_color=True,
                supports_inline_fields=True,
                supports_links=True,
                supports_media=True,
                max_media_items=1,
                supports_update=False,
                supports_tags=True,
                notes=(
                    "Slack Incoming Webhooks accept Block Kit payloads (up to 50 blocks, "
                    "150-char headers, 3,000-char mrkdwn sections, and 10 fields per section) "
                    "plus a plain-text fallback for notifications. Message edits are not supported "
                    "by incoming webhooks."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: SlackWebhookSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = create_safe_session(
            ctx.network_policy, timeout=aiohttp.ClientTimeout(total=15)
        )
        self._sink = SlackWebhookSink(self._session, network_policy=ctx.network_policy)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("slack.webhook", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        path = str(probe.get("path") or "")
        if host != "hooks.slack.com" or not path.startswith("/services/"):
            return None
        return {
            "kind": "destination",
            "type": "slack.webhook",
            "label": "Slack Incoming Webhook",
            "confidence": "high",
            "reason": "Recognized Slack Incoming Webhook URL (hooks.slack.com/services/...).",
            "suggested_id": "slack_channel",
            "suggested_settings": {},
        }

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "slack.webhook": {
                    "type": "object",
                    "x-category": "messaging",
                    "title": "Slack Incoming Webhook",
                    "description": (
                        "Create an Incoming Webhook URL in your Slack App settings "
                        "(https://hooks.slack.com/services/...)."
                    ),
                    "required": ["webhook_url"],
                    "properties": {
                        "webhook_url": {
                            "type": "string",
                            "title": "Webhook URL",
                            "format": "password",
                        },
                        "use_attachments": {
                            "type": "boolean",
                            "title": "Wrap blocks in colored attachment bar",
                            "default": True,
                        },
                        "username": {
                            "type": "string",
                            "title": "Display Username Override (optional, legacy webhooks)",
                        },
                        "icon_emoji": {
                            "type": "string",
                            "title": "Icon Emoji Override (optional, e.g. :rocket:)",
                        },
                    },
                }
            }
        }
