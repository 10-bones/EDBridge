"""AccessInterface lifecycle wrapper for the Discord App / Bot interface."""

from __future__ import annotations

import logging

import aiohttp

from edbridge.core.config import DiscordAppInterfaceConfig, OutboundNetworkPolicy
from edbridge.core.interfaces import AccessInterface
from edbridge.core.net import create_safe_session, safe_request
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
        self._network_policy: OutboundNetworkPolicy | None = None

    async def start(self, ctx: InterfaceContext) -> None:
        if not self._config.enabled:
            return
        self._network_policy = ctx.app.config.effective_network_policy()
        self._session = create_safe_session(
            self._network_policy, timeout=aiohttp.ClientTimeout(total=20)
        )
        if self._config.register_commands_on_start:
            await self.register_commands()

        if self._config.mode == "gateway":
            if not self._config.bot_token.strip():
                ctx.logger.warning(
                    "Discord App interface is in 'gateway' mode but bot_token is empty; skipping WS"
                )
                return
            # Read live RBAC & routes from BridgeApp on every interaction so hot-reloads take effect
            handler = DiscordInteractionHandler(ctx.app)
            self._gateway = DiscordGatewayClient(
                self._config,
                handler,
                self._session,
                network_policy=self._network_policy,
            )
            self._gateway.start()
            ctx.logger.info(
                "Discord App Gateway interface started (command=/%s)",
                self._config.command_name,
            )
        else:
            ctx.logger.info(
                "Discord App HTTP interactions interface active at POST /discord/interactions"
            )

    async def register_commands_detailed(
        self,
        *,
        session: aiohttp.ClientSession | None = None,
        network_policy: OutboundNetworkPolicy | None = None,
    ) -> tuple[bool, list[str]]:
        """Bulk-overwrite global or per-guild slash commands, returning (ok, errors)."""
        app_id = self._config.application_id.strip()
        token = self._config.bot_token.strip()
        active_session = session or self._session
        policy = network_policy if network_policy is not None else self._network_policy
        if not app_id or not token:
            return False, ["application_id and bot_token are required"]
        if active_session is None:
            return False, ["HTTP client session is not initialized"]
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
        errors: list[str] = []
        for url in targets:
            try:
                async with safe_request(
                    active_session,
                    "PUT",
                    url,
                    policy=policy,
                    headers=headers,
                    json=commands,
                ) as resp:
                    if resp.status >= 400:
                        body_txt = (await resp.text()).strip()
                        msg = f"HTTP {resp.status}: {body_txt[:240]}" if body_txt else (
                            f"HTTP {resp.status}"
                        )
                        errors.append(msg)
                        logger.warning(
                            "Failed registering Discord slash commands at %s (%s)",
                            url,
                            msg,
                        )
            except Exception as exc:
                errors.append(str(exc))
                logger.exception("Error registering Discord slash commands at %s", url)
        return len(errors) == 0, errors

    async def register_commands(
        self,
        *,
        session: aiohttp.ClientSession | None = None,
        network_policy: OutboundNetworkPolicy | None = None,
    ) -> bool:
        """Bulk-overwrite global or per-guild slash commands using the Discord REST API."""
        ok, _ = await self.register_commands_detailed(
            session=session, network_policy=network_policy
        )
        return ok

    async def stop(self) -> None:
        if self._gateway is not None:
            await self._gateway.stop()
            self._gateway = None
        if self._session is not None:
            await self._session.close()
            self._session = None
