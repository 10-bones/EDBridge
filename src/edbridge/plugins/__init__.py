"""Built-in plugins package."""

from __future__ import annotations

from edbridge.core.interfaces import BridgePlugin


def get_builtin_plugins() -> list[BridgePlugin]:
    """Return fresh instances of all built-in ED-Bridge plugins."""
    return []
