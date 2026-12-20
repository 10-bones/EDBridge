"""Discord App / Bot Access Interface (slash commands, buttons, Gateway & HTTP interactions)."""

from __future__ import annotations

from edbridge.interfaces.discord_app.gateway import DiscordGatewayClient
from edbridge.interfaces.discord_app.interactions import (
    DiscordInteractionHandler,
    build_slash_commands,
    verify_discord_signature,
)
from edbridge.interfaces.discord_app.interface import DiscordAppInterface

__all__ = [
    "DiscordAppInterface",
    "DiscordGatewayClient",
    "DiscordInteractionHandler",
    "build_slash_commands",
    "verify_discord_signature",
]
