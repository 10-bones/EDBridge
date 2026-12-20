"""Generic JSON HTTP Webhook destination plugin."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import DestinationFormatSpec, PluginManifest, PluginProvides
from edbridge.core.markup import render_html, render_plain
from edbridge.core.net import safe_request
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry


class GenericWebhookSink(EventSink):
    """POSTs a clean normalized JSON payload to any HTTP webhook endpoint."""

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
        url = str(settings.get("webhook_url") or "").strip()
        if not url:
            return DeliveryReceipt(
                destination_id=destination_id, success=False, error="webhook_url is required"
            )
        headers: dict[str, str] = {"Content-Type": "application/json"}
        token = str(settings.get("token") or "").strip()
        header_name = str(settings.get("auth_header") or "Authorization").strip()
        if token:
            headers[header_name] = f"Bearer {token}" if header_name == "Authorization" else token

        payload = {
            "title": message.title,
            "description": message.description,
            "plain": render_plain(message.description),
            "html": render_html(message.description),
            "fields": [f.model_dump(mode="json") for f in message.fields],
            "media": [m.model_dump(mode="json") for m in message.media],
            "tags": list(message.tags),
            "severity": message.severity,
            "color": message.color,
            "url": message.url,
            "footer": message.footer,
            "timestamp": message.timestamp.isoformat(),
        }
        try:
            async with safe_request(
                self._session,
                "POST",
                url,
                policy=self._network_policy,
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=f"Webhook HTTP {resp.status}: {text[:200]}",
                    )
                return DeliveryReceipt(destination_id=destination_id, success=True)
        except Exception as exc:
            return DeliveryReceipt(destination_id=destination_id, success=False, error=str(exc))


class GenericWebhookPlugin(BridgePlugin):
    """Provides the ``webhook.generic`` destination sink for custom HTTP receivers."""

    plugin_id = "generic_webhook"
    version = "0.1.0"
    description = "POST normalized JSON messages to any custom HTTP webhook URL"
    manifest = PluginManifest(
        plugin_id="generic_webhook",
        name="Generic Webhook",
        version="0.1.0",
        description="Send structured JSON payloads to any HTTP endpoint or automation receiver.",
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["destination", "messaging", "webhook", "automation"],
        group="servers_automation",
        provides=PluginProvides(sinks=["webhook.generic"]),
        destination_formats={
            "webhook.generic": DestinationFormatSpec(
                display_name="Generic JSON Webhook",
                markup="json",
                preview_style="json",
                max_title_chars=None,
                max_body_chars=None,
                max_total_chars=None,
                recommended_body_chars=4000,
                max_fields=100,
                supports_color=True,
                supports_inline_fields=True,
                supports_links=True,
                supports_media=True,
                max_media_items=20,
                supports_update=False,
                supports_tags=True,
                notes=(
                    "Delivers the full normalized OutboundMessage JSON (markdown, plain text, "
                    "fields, media, and tags) to any HTTP receiver."
                ),
            )
        },
    )

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._sink: GenericWebhookSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self._sink = GenericWebhookSink(self._session, network_policy=ctx.network_policy)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("webhook.generic", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "webhook.generic": {
                    "type": "object",
                    "x-category": "messaging",
                    "title": "Generic JSON Webhook",
                    "required": ["webhook_url"],
                    "properties": {
                        "webhook_url": {
                            "type": "string",
                            "title": "Webhook URL",
                            "format": "password",
                        },
                        "auth_header": {
                            "type": "string",
                            "title": "Auth Header Name (optional)",
                            "default": "Authorization",
                        },
                        "token": {
                            "type": "string",
                            "title": "Bearer Token / Secret (optional)",
                            "format": "password",
                        },
                    },
                }
            }
        }
