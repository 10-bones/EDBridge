"""Convert destination-agnostic OutboundMessages into Discord Embed JSON."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from edbridge.core.events import MessageAction, OutboundMessage
from edbridge.core.markup import render_discord

logger = logging.getLogger(__name__)

SEVERITY_COLORS: dict[str, int] = {
    "info": 0x58A6FF,
    "success": 0x3FB950,
    "warning": 0xD29922,
    "error": 0xF85149,
}

BUTTON_STYLES: dict[str, int] = {
    "primary": 1,
    "secondary": 2,
    "success": 3,
    "danger": 4,
    "link": 5,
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


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def _unique_custom_id(prefix: str, ref: str, used: set[str]) -> str | None:
    """Build a Discord-valid unique custom_id (<= 100 chars), or None if unrepresentable."""
    max_len = 100
    full = f"{prefix}{ref}"
    if len(full) > max_len:
        logger.warning(
            "Omitting Discord button action: custom_id '%s...' exceeds 100-char limit (%d chars)",
            full[:40],
            len(full),
        )
        return None
    if full not in used:
        used.add(full)
        return full
    counter = 2
    while True:
        suffix = f"#{counter}"
        candidate = f"{full}{suffix}"
        if len(candidate) > max_len:
            logger.warning(
                "Omitting duplicate Discord button action: disambiguated custom_id exceeds "
                "100-char limit (%d chars)",
                len(candidate),
            )
            return None
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


def build_action_components(actions: list[MessageAction]) -> list[dict[str, Any]]:
    """Convert OutboundMessage.actions into Discord Action Row button components.

    Discord limits messages to at most 5 Action Rows of up to 5 buttons each (25 total),
    requires ``http://`` or ``https://`` for link buttons, and forbids duplicate ``custom_id``s.
    """
    buttons: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for act in actions[:25]:
        ref = act.ref.strip()
        if not ref:
            continue
        label = _truncate(act.label.strip() or ref, 80)
        if act.action == "link":
            if not _is_http_url(ref):
                continue
            buttons.append(
                {
                    "type": 2,
                    "style": BUTTON_STYLES["link"],
                    "label": label,
                    "url": ref,
                }
            )
        elif act.action == "trigger_route":
            cid = _unique_custom_id("edb:trigger:", ref, used_ids)
            if cid is None:
                continue
            style_code = BUTTON_STYLES.get(act.style, BUTTON_STYLES["secondary"])
            if style_code == BUTTON_STYLES["link"]:
                style_code = BUTTON_STYLES["primary"]
            buttons.append(
                {
                    "type": 2,
                    "style": style_code,
                    "label": label,
                    "custom_id": cid,
                }
            )
        elif act.action == "fire_timer":
            cid = _unique_custom_id("edb:timer:", ref, used_ids)
            if cid is None:
                continue
            style_code = BUTTON_STYLES.get(act.style, BUTTON_STYLES["secondary"])
            if style_code == BUTTON_STYLES["link"]:
                style_code = BUTTON_STYLES["secondary"]
            buttons.append(
                {
                    "type": 2,
                    "style": style_code,
                    "label": label,
                    "custom_id": cid,
                }
            )

    rows: list[dict[str, Any]] = []
    for idx in range(0, len(buttons), 5):
        rows.append({"type": 1, "components": buttons[idx : idx + 5]})
    return rows


def build_app_message_payload(
    message: OutboundMessage, *, include_empty_components: bool = False
) -> dict[str, Any]:
    """Build a Discord Bot / App REST message payload including embeds and button rows."""
    payload: dict[str, Any] = {"embeds": [build_embed(message)]}
    components = build_action_components(message.actions)
    if components or include_empty_components:
        payload["components"] = components
    return payload
