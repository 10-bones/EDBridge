"""Discord plugin (Webhooks v1)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import (
    DestinationFormatSpec,
    PluginManifest,
    PluginProvides,
    PluginStudioConfig,
    StudioSetupField,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.plugins.discord.webhook import DiscordWebhookSink


class DiscordPlugin(BridgePlugin):
    """Provides the generic ``discord.webhook`` destination sink."""

    plugin_id = "discord"
    version = "0.1.0"
    description = "Discord Webhook destination sink (POST and PATCH with rate limiting)"
    default_permissions = (Permission.STATE_READ, Permission.STATE_WRITE)
    manifest = PluginManifest(
        plugin_id="discord",
        name="Discord Webhooks",
        version="0.1.0",
        description="Posts and updates rich Discord webhook embeds with rate-limit handling.",
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["destination", "discord", "webhook"],
        group="servers_messaging",
        required_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(sinks=["discord.webhook"]),
        destination_formats={
            "discord.webhook": DestinationFormatSpec(
                display_name="Discord Webhook Embed",
                markup="discord_markdown",
                preview_style="embed",
                max_title_chars=256,
                max_body_chars=4096,
                max_total_chars=6000,
                recommended_body_chars=1800,
                max_fields=25,
                max_field_name_chars=256,
                max_field_value_chars=1024,
                max_footer_chars=2048,
                supports_color=True,
                supports_inline_fields=True,
                supports_links=True,
                supports_media=True,
                max_media_items=1,
                supports_update=True,
                supports_tags=True,
                notes=(
                    "Discord embeds allow up to 25 fields (max 3 inline per row) and 6,000 total "
                    "characters across title, body, fields, and footer. Supports PATCH updates."
                ),
            )
        },
        studio=PluginStudioConfig(
            setup_fields=[
                StudioSetupField(
                    key="discord_webhook",
                    label="Discord Webhook URL (optional)",
                    secret=True,
                    placeholder="https://discord.com/api/webhooks/...",
                )
            ]
        ),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self._sink: DiscordWebhookSink | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        timeout = aiohttp.ClientTimeout(total=15)
        self._session = aiohttp.ClientSession(timeout=timeout)
        self._sink = DiscordWebhookSink(ctx, self._session)

    def register(self, registry: PluginRegistry) -> None:
        if self._sink is not None:
            registry.register_sink("discord.webhook", self._sink)

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True, "mode": "webhooks_v1"}

    def config_schemas(self) -> dict[str, Any]:
        return {
            "destinations": {
                "discord.webhook": {
                    "type": "object",
                    "x-category": "messaging",
                    "title": "Discord Webhook",
                    "required": ["webhook_url"],
                    "properties": {
                        "webhook_url": {
                            "type": "string",
                            "title": "Webhook URL",
                            "format": "password",
                        },
                        "username": {"type": "string", "title": "Display Username"},
                        "avatar_url": {"type": "string", "title": "Avatar URL"},
                    },
                }
            }
        }

    def bootstrap_config(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "permissions": [p.value for p in self.default_permissions],
            "settings": {},
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        webhook = str(answers.get("discord_webhook") or "").strip()
        if not webhook:
            return {}
        return {
            "env": {"DISCORD_WEBHOOK_URL": webhook},
            "destinations": {
                "discord_main": {
                    "plugin": "discord.webhook",
                    "enabled": True,
                    "settings": {"webhook_url": "${DISCORD_WEBHOOK_URL}", "username": "ED-Bridge"},
                }
            },
        }

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        host = str(probe.get("host") or "").lower()
        path = str(probe.get("path") or "").lower()
        url = str(probe.get("url") or "")
        if ("discord.com" in host or "discordapp.com" in host) and "/api/webhooks/" in path:
            return {
                "kind": "destination",
                "type": "discord.webhook",
                "label": "Discord Channel Webhook",
                "confidence": "high",
                "reason": "Recognized Discord Webhook URL.",
                "suggested_id": "discord_channel",
                "suggested_settings": {"webhook_url": url, "username": "ED-Bridge"},
            }
        return None
