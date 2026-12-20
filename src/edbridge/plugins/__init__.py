"""Built-in plugins package."""

from __future__ import annotations

from edbridge.core.interfaces import BridgePlugin
from edbridge.plugins.discord import DiscordPlugin
from edbridge.plugins.edsm import EdsmPlugin
from edbridge.plugins.elite_dangerous import EliteDangerousPlugin
from edbridge.plugins.email_smtp import EmailSmtpPlugin
from edbridge.plugins.generic_webhook import GenericWebhookPlugin
from edbridge.plugins.http_json import HttpJsonPlugin
from edbridge.plugins.inara import InaraPlugin
from edbridge.plugins.ntfy import NtfyPlugin
from edbridge.plugins.raven_colonial import RavenColonialPlugin
from edbridge.plugins.twilio_sms import TwilioSmsPlugin


def get_core_plugins() -> list[BridgePlugin]:
    """Return fresh instances of domain-agnostic universal Core connectors only."""
    return [
        DiscordPlugin(),
        NtfyPlugin(),
        TwilioSmsPlugin(),
        EmailSmtpPlugin(),
        GenericWebhookPlugin(),
        HttpJsonPlugin(),
    ]


def get_builtin_plugins(*, include_domain_plugins: bool = True) -> list[BridgePlugin]:
    """Return fresh instances of built-in ED-Bridge plugins.

    Pass ``include_domain_plugins=False`` to load only domain-agnostic Core connectors
    (recommended when deploying non-gaming Bridge Packs).
    """
    core = get_core_plugins()
    if not include_domain_plugins:
        return core
    return [
        EliteDangerousPlugin(),
        RavenColonialPlugin(),
        InaraPlugin(),
        EdsmPlugin(),
        *core,
    ]
