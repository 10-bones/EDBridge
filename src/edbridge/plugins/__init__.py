"""Built-in plugins package."""

from __future__ import annotations

from edbridge.core.interfaces import BridgePlugin
from edbridge.plugins.discord import DiscordPlugin
from edbridge.plugins.edsm import EdsmPlugin
from edbridge.plugins.elite_dangerous import EliteDangerousPlugin
from edbridge.plugins.inara import InaraPlugin
from edbridge.plugins.raven_colonial import RavenColonialPlugin


def get_builtin_plugins() -> list[BridgePlugin]:
    """Return fresh instances of all built-in ED-Bridge plugins."""
    return [
        EliteDangerousPlugin(),
        RavenColonialPlugin(),
        InaraPlugin(),
        EdsmPlugin(),
        DiscordPlugin(),
    ]
