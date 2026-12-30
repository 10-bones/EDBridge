"""Built-in domain-agnostic Core plugins package."""

from __future__ import annotations

from edbridge.core.interfaces import BridgePlugin
from edbridge.plugins.discord import DiscordPlugin
from edbridge.plugins.email_smtp import EmailSmtpPlugin
from edbridge.plugins.generic_webhook import GenericWebhookPlugin
from edbridge.plugins.gotify import GotifyPlugin
from edbridge.plugins.http_json import HttpJsonPlugin
from edbridge.plugins.ntfy import NtfyPlugin
from edbridge.plugins.slack import SlackPlugin
from edbridge.plugins.twilio_sms import TwilioSmsPlugin


def get_core_plugins() -> list[BridgePlugin]:
    """Return fresh instances of domain-agnostic universal Core connectors."""
    return [
        DiscordPlugin(),
        GotifyPlugin(),
        NtfyPlugin(),
        SlackPlugin(),
        TwilioSmsPlugin(),
        EmailSmtpPlugin(),
        GenericWebhookPlugin(),
        HttpJsonPlugin(),
    ]


def get_builtin_plugins(*, include_domain_plugins: bool = False) -> list[BridgePlugin]:
    """Return fresh instances of built-in ED-Bridge Core plugins.

    Domain-specific plugins (such as Elite Dangerous or DevOps packs) ship inside
    self-contained Bridge Packs (``.ebpack`` or ``edbridge.packs`` entry points) and
    are loaded dynamically at runtime rather than baked into Core.
    """
    _ = include_domain_plugins
    return get_core_plugins()
