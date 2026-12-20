"""AccessInterface lifecycle wrapper for the Discord App / Bot interface."""

from __future__ import annotations

import logging

import aiohttp

from edbridge.core.config import DiscordAppInterfaceConfig
from edbridge.core.interfaces import AccessInterface
from edbridge.core.permissions import InterfaceContext
from edbridge.interfaces.discord_app.gateway import DiscordGatewayClient
from edbridge.interfaces.discord_app.interactions import (
    DiscordInteractionHandler,
    build_slash_commands,
)

logger = logging.getLogger(__name__)


class DiscordAppInterface(AccessInterface):
    """Runs Discord slash command registration and (in gateway mode) the outbound WebSocket."""

    interface_id = "discord_app"

    def __init__(self, config: DiscordAppInterfaceConfig) -> None:
        self._config = config
        self._session: aiohttp.ClientSession | None = None
        self._gateway: DiscordGatewayClient | None = None

    async def start(self, ctx: InterfaceContext) -> None:
        if not self._config.enabled:
            return
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        if self._config.register_commands_on_start:
            await self.register_commands()

        if self._config.mode == "gateway":
            if not self._config.bot_token.strip():
                ctx.logger.warning(
                    "Discord App interface is in 'gateway' mode but bot_token is empty; skipping WS"
                )
                return
            handler = DiscordInteractionHandler(ctx.app, self._config)
            self._gateway = DiscordGatewayClient(self._config, handler, self._session)
            self._gateway.start()
            ctx.logger.info(
                "Discord App Gateway interface started (command=/%s)",
                self._config.command_name,
            )
        else:
            ctx.logger.info(
                "Discord App HTTP interactions interface active at POST /discord/interactions"
            )

    async def register_commands(self) -> bool:
        """Bulk-overwrite global or per-guild slash commands using the Discord REST API."""
        app_id = self._config.application_id.strip()
        token = self._config.bot_token.strip()
        if not app_id or not token or self._session is None:
            return False
        commands = build_slash_commands(self._config.command_name)
        api_base = self._config.api_base_url.rstrip("/")
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        }
        targets = (
            [
                f"{api_base}/applications/{app_id}/guilds/{gid}/commands"
                for gid in self._config.guild_ids
            ]
            if self._config.guild_ids
            else [f"{api_base}/applications/{app_id}/commands"]
        )
        ok_all = True
        for url in targets:
            try:
                async with self._session.put(url, headers=headers, json=commands) as resp:
                    if resp.status >= 400:
                        ok_all = False
                        logger.warning(
                            "Failed registering Discord slash commands at %s (HTTP %s): %s",
                            url,
                            resp.status,
                            await resp.text(),
                        )
            except Exception:
                ok_all = False
                logger.exception("Error registering Discord slash commands at %s", url)
        return ok_all

    async def stop(self) -> None:
        if self._gateway is not None:
            await self._gateway.stop()
            self._gateway = None
        if self._session is not None:
            await self._session.close()
            self._session = None
