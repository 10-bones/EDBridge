"""Twilio SMS/MMS destination plugin (REST API via aiohttp)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.config import OutboundNetworkPolicy
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_plain
from edbridge.core.net import safe_request
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry

MAX_SMS_CHARS = 1600


def _format_sms(message: OutboundMessage, max_chars: int = MAX_SMS_CHARS) -> str:
    parts = [message.title]
    if message.description:
        parts.append(render_plain(message.description))
    for fld in message.fields:
        val = render_plain(fld.value)
        if fld.name.strip("\u200b ") or val.strip("\u200b "):
            parts.append(f"{fld.name}: {val}" if fld.name.strip("\u200b ") else val)
    if message.url:
        parts.append(message.url)
    text = "\n".join(parts)
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


class TwilioSmsSink(EventSink):
    """Sends SMS/MMS messages via Twilio's Messages REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        network_policy: OutboundNetworkPolicy | None = None,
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
        sid = str(settings.get("account_sid") or "").strip()
        auth_token = str(settings.get("auth_token") or "").strip()
        from_num = str(settings.get("from_number") or "").strip()
        raw_to = str(settings.get("to_numbers") or settings.get("to_number") or "").strip()
        recipients = [n.strip() for n in raw_to.split(",") if n.strip()]

        if not (sid and auth_token and from_num and recipients):
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Twilio requires account_sid, auth_token, from_number, and to_numbers",
            )

        base_url = str(settings.get("base_url") or "https://api.twilio.com").rstrip("/")
        url = f"{base_url}/2010-04-01/Accounts/{sid}/Messages.json"
        body_text = _format_sms(message)
        auth = aiohttp.BasicAuth(sid, auth_token)

        sids: list[str] = []
        errors: list[str] = []
        for to_num in recipients:
            form: dict[str, str] = {"From": from_num, "To": to_num, "Body": body_text}
            if message.media:
                form["MediaUrl"] = message.media[0].url
            try:
                async with safe_request(
                    self._session,
                    "POST",
                    url,
                    policy=self._network_policy,
                    data=form,
                    auth=auth,
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 400:
                        msg = data.get("message") if isinstance(data, dict) else str(data)
                        errors.append(f"{to_num}: HTTP {resp.status} {msg}")
                    elif isinstance(data, dict) and data.get("sid"):
                        sids.append(str(data["sid"]))
            except Exception as exc:
                errors.append(f"{to_num}: {exc}")

        if errors and not sids:
            return DeliveryReceipt(
                destination_id=destination_id, success=False, error="; ".join(errors)
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=",".join(sids) or None,
            error="; ".join(errors) if errors else None,
        )


class TwilioSmsPlugin(BridgePlugin):
    """Provides the ``sms.twilio`` SMS/MMS destination sink."""

    plugin_id = "twilio_sms"
    version = "0.1.0"
    description = "Send SMS and MMS text messages via Twilio REST API"
    manifest = PluginManifest(
        plugin_id="twilio_sms",
        name="Twilio SMS",
        version="0.1.0",
        description=(
            "Deliver plain-text SMS (and MMS when media is attached) via Twilio. "
            "Supports multiple comma-separated recipient phone numbers in E.164 format."
        ),
        author="ED-Bridge Contributors",
        license="MIT",
        homepage="https://www.twilio.com/docs/messaging/api",
        tags=["destination", "sms", "mobile"],
        group="servers_personal",
        provides=PluginProvides(sinks=["sms.twilio"]),
        destination_formats={
            "sms.twilio": DestinationFormatSpec(
                display_name="Twilio SMS / MMS",
                markup="plain",
                preview_style="sms",
                max_title_chars=0,
                max_body_chars=1600,
                max_total_chars=1600,
                recommended_body_chars=160,
                segment_chars=160,
                max_fields=0,
                supports_color=False,
                supports_inline_fields=False,
                supports_links=False,
                supports_media=True,
                max_media_items=10,
                supports_update=False,
                supports_tags=False,
                notes=(
                    "Plain-text SMS strips Markdown and merges title + fields into one message "
                    "(hard limit 1,600 chars; billed per 160-char GSM-7 segment, or 70 with emoji)."
                    " Attach an image URL to send as MMS."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: TwilioSmsSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        self._sink = TwilioSmsSink(self._session, network_policy=ctx.network_policy)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("sms.twilio", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "sms.twilio": {
                    "type": "object",
                    "x-category": "sms",
                    "title": "Twilio SMS / MMS",
                    "required": ["account_sid", "auth_token", "from_number", "to_numbers"],
                    "properties": {
                        "account_sid": {"type": "string", "title": "Account SID (AC...)"},
                        "auth_token": {
                            "type": "string",
                            "title": "Auth Token",
                            "format": "password",
                        },
                        "from_number": {
                            "type": "string",
                            "title": "From Number (E.164, e.g. +15551234567)",
                        },
                        "to_numbers": {
                            "type": "string",
                            "title": "To Numbers (comma-separated E.164)",
                        },
                    },
                }
            }
        }
