"""Plugin discovery and capability registry."""

from __future__ import annotations

import logging
from importlib import metadata
from typing import Any

from edbridge.core.interfaces import (
    BridgePlugin,
    ContextProvider,
    EventFilter,
    EventIngestor,
    EventSink,
    EventSource,
    MessageFormatter,
    TargetPoller,
)

logger = logging.getLogger(__name__)


class PluginRegistry:
    """Central catalog mapping capability names to plugin-provided implementations."""

    def __init__(self) -> None:
        self.plugins: dict[str, BridgePlugin] = {}
        self.sources: dict[str, EventSource] = {}
        self.ingestors: dict[str, EventIngestor] = {}
        self.pollers: dict[str, TargetPoller] = {}
        self.providers: dict[str, ContextProvider] = {}
        self.filters: dict[str, EventFilter] = {}
        self.formatters: dict[str, MessageFormatter] = {}
        self.sinks: dict[str, EventSink] = {}

    def register_plugin(self, plugin: BridgePlugin) -> None:
        self.plugins[plugin.plugin_id] = plugin

    def register_source(self, target_type: str, source: EventSource) -> None:
        self.sources[target_type] = source

    def register_ingestor(self, source_type: str, ingestor: EventIngestor) -> None:
        self.ingestors[source_type] = ingestor

    def register_poller(self, target_type: str, poller: TargetPoller) -> None:
        self.pollers[target_type] = poller

    def register_provider(self, name: str, provider: ContextProvider) -> None:
        self.providers[name] = provider

    def register_filter(self, name: str, event_filter: EventFilter) -> None:
        self.filters[name] = event_filter

    def register_formatter(self, name: str, formatter: MessageFormatter) -> None:
        self.formatters[name] = formatter

    def register_sink(self, destination_type: str, sink: EventSink) -> None:
        self.sinks[destination_type] = sink

    def summary(self) -> list[dict[str, Any]]:
        return [
            {
                "plugin_id": p.plugin_id,
                "version": p.version,
                "description": p.description,
                "default_permissions": [perm.value for perm in p.default_permissions],
            }
            for p in self.plugins.values()
        ]


def discover_entrypoint_plugins(group: str = "edbridge.plugins") -> list[type[BridgePlugin]]:
    """Discover third-party BridgePlugin classes via Python entry_points."""
    found: list[type[BridgePlugin]] = []
    for ep in metadata.entry_points(group=group):
        try:
            loaded = ep.load()
            if isinstance(loaded, type) and issubclass(loaded, BridgePlugin):
                found.append(loaded)
            else:
                logger.warning(
                    "Ignoring invalid entrypoint '%s': not a BridgePlugin class", ep.name
                )
        except Exception:
            logger.exception("Failed to load plugin entrypoint '%s'", ep.name)
    return found
