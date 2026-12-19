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


def get_builtin_plugins() -> list[BridgePlugin]:
    """Return fresh instances of all built-in ED-Bridge plugins."""
    return [
        EliteDangerousPlugin(),
        RavenColonialPlugin(),
        InaraPlugin(),
        EdsmPlugin(),
        DiscordPlugin(),
        NtfyPlugin(),
        TwilioSmsPlugin(),
        EmailSmtpPlugin(),
        GenericWebhookPlugin(),
        HttpJsonPlugin(),
    ]
