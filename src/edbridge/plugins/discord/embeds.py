"""Convert destination-agnostic OutboundMessages into Discord Embed JSON."""

from __future__ import annotations

from typing import Any

from edbridge.core.events import OutboundMessage
from edbridge.core.markup import render_discord

SEVERITY_COLORS: dict[str, int] = {
    "info": 0x58A6FF,
    "success": 0x3FB950,
    "warning": 0xD29922,
    "error": 0xF85149,
}

MAX_TITLE = 256
MAX_DESCRIPTION = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_FOOTER = 2048
MAX_EMBED_TOTAL = 6000


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def build_embed(message: OutboundMessage) -> dict[str, Any]:
    """Build a Discord embed dict enforcing Discord's strict size limits.

    Note: ``message.actions`` are intentionally ignored for plain webhooks in v1.
    """
    title = _truncate(message.title, MAX_TITLE)
    description = _truncate(render_discord(message.description), MAX_DESCRIPTION)
    footer_text = _truncate(message.footer, MAX_FOOTER) if message.footer else ""

    budget = MAX_EMBED_TOTAL - len(title) - len(footer_text)
    if len(description) > budget:
        description = _truncate(description, max(0, budget))
    budget -= len(description)

    fields: list[dict[str, Any]] = []
    for fld in message.fields[:MAX_FIELDS]:
        name = _truncate(fld.name or "\u200b", MAX_FIELD_NAME)
        value = _truncate(render_discord(fld.value) or "\u200b", MAX_FIELD_VALUE)
        cost = len(name) + len(value)
        if cost > budget:
            if budget <= len(name) + 4:
                break
            value = _truncate(value, budget - len(name))
            cost = len(name) + len(value)
        fields.append({"name": name, "value": value, "inline": fld.inline})
        budget -= cost

    embed: dict[str, Any] = {
        "title": title,
        "color": message.color
        if message.color is not None
        else SEVERITY_COLORS.get(message.severity, 0x58A6FF),
        "timestamp": message.timestamp.isoformat(),
    }
    if description:
        embed["description"] = description
    if message.url:
        embed["url"] = message.url
    if fields:
        embed["fields"] = fields
    if message.media and message.media[0].kind == "image" and message.media[0].url:
        embed["image"] = {"url": message.media[0].url}
    if footer_text:
        embed["footer"] = {"text": footer_text}
    return embed


def build_webhook_payload(
    message: OutboundMessage,
    *,
    username: str | None = None,
    avatar_url: str | None = None,
) -> dict[str, Any]:
    """Wrap an OutboundMessage embed into a Discord Webhook execution payload."""
    payload: dict[str, Any] = {"embeds": [build_embed(message)]}
    if username:
        payload["username"] = username
    if avatar_url:
        payload["avatar_url"] = avatar_url
    return payload
