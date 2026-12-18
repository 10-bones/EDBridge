"""Discord plugin (Webhooks v1)."""

from __future__ import annotations

from typing import Any

import aiohttp

from edbridge.core.interfaces import BridgePlugin
from edbridge.core.manifest import PluginManifest, PluginProvides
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
        required_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(sinks=["discord.webhook"]),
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
