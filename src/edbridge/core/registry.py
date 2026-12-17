"""Plugin discovery and capability registry."""

from __future__ import annotations

import importlib.util
import logging
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

from edbridge.core.interfaces import (
    BridgePlugin,
    ContextProvider,
    EventFilter,
    EventIngestor,
    EventSink,
    EventSource,
    MessageFormatter,
    MutationSink,
    TargetPoller,
)
from edbridge.core.schema import TypeDescriptor, TypeRegistry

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
        self.mutation_sinks: dict[str, MutationSink] = {}
        self.types = TypeRegistry()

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

    def register_mutation_sink(self, destination_type: str, sink: MutationSink) -> None:
        self.mutation_sinks[destination_type] = sink

    def register_type(self, descriptor: TypeDescriptor) -> None:
        self.types.register(descriptor)

    def config_schemas(self) -> dict[str, Any]:
        """Collect JSON Schemas for all registered plugins, targets, and destinations."""
        out: dict[str, Any] = {"plugins": {}, "targets": {}, "destinations": {}}
        for pid, plugin in self.plugins.items():
            schemas = plugin.config_schemas() or {}
            if "plugin" in schemas:
                out["plugins"][pid] = schemas["plugin"]
            for k, v in schemas.get("targets", {}).items():
                out["targets"][k] = v
            for k, v in schemas.get("destinations", {}).items():
                out["destinations"][k] = v
        return out

    def list_formatters(self) -> list[str]:
        return sorted(self.formatters.keys())

    def list_enrichers(self) -> list[str]:
        return sorted(self.providers.keys())

    def list_sink_types(self) -> list[str]:
        return sorted(self.sinks.keys())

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


def discover_directory_plugins(plugins_dir: Path) -> list[type[BridgePlugin]]:
    """Load drop-in BridgePlugin classes from ``<plugins_dir>/<name>/plugin.py``.

    Enables third-party plugins on frozen Windows binaries / Docker without a venv.
    """
    found: list[type[BridgePlugin]] = []
    if not plugins_dir.is_dir():
        return found
    for child in sorted(plugins_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if child.name.endswith(".disabled"):
            continue
        entry = child / "plugin.py"
        if not entry.is_file():
            continue
        mod_name = f"edbridge_ext_{child.name}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, entry)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
            for attr in vars(module).values():
                if (
                    isinstance(attr, type)
                    and issubclass(attr, BridgePlugin)
                    and attr is not BridgePlugin
                    and getattr(attr, "plugin_id", None)
                ):
                    found.append(attr)
        except Exception:
            logger.exception("Failed to load drop-in plugin from '%s'", entry)
    return found
