"""Plugin discovery and capability registry."""

from __future__ import annotations

import importlib.util
import logging
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

from edbridge import __version__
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
from edbridge.core.manifest import AlignmentReport, PluginManifest, parse_semver
from edbridge.core.permissions import Permission
from edbridge.core.schema import CORE_TRAIT_MODELS, TypeDescriptor, TypeRegistry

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
        self.manifests: dict[str, PluginManifest] = {}
        self.alignments: dict[str, AlignmentReport] = {}
        self._owners: dict[tuple[str, str], str] = {}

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

    def _bucket_snapshot(self) -> dict[str, dict[str, int]]:
        return {
            "sources": {k: id(v) for k, v in self.sources.items()},
            "ingestors": {k: id(v) for k, v in self.ingestors.items()},
            "pollers": {k: id(v) for k, v in self.pollers.items()},
            "providers": {k: id(v) for k, v in self.providers.items()},
            "filters": {k: id(v) for k, v in self.filters.items()},
            "formatters": {k: id(v) for k, v in self.formatters.items()},
            "sinks": {k: id(v) for k, v in self.sinks.items()},
            "mutation_sinks": {k: id(v) for k, v in self.mutation_sinks.items()},
            "types": {d.type_id: id(d) for d in self.types.list_all()},
        }

    def register_plugin_with_alignment(
        self,
        plugin: BridgePlugin,
        *,
        granted_permissions: set[Permission],
        settings: dict[str, Any],
    ) -> AlignmentReport:
        """Register a plugin and validate its manifest contract at registration time."""
        manifest = plugin.get_manifest()
        report = AlignmentReport(plugin_id=manifest.plugin_id)

        if manifest.plugin_id != plugin.plugin_id:
            report.add_error(
                f"Manifest plugin_id '{manifest.plugin_id}' does not match '{plugin.plugin_id}'"
            )

        if parse_semver(__version__) < parse_semver(manifest.min_core_version):
            report.add_error(
                f"Requires core >= {manifest.min_core_version} (running {__version__})"
            )

        for perm in manifest.required_permissions:
            if perm not in granted_permissions:
                report.add_error(f"Missing required permission '{perm.value}'")
        for perm in manifest.optional_permissions:
            if perm not in granted_permissions:
                report.missing_optional_permissions.append(perm.value)

        for key in manifest.requires.config_keys:
            if not settings.get(key):
                report.add_warning(f"Required config key '{key}' is not set")

        before = self._bucket_snapshot()
        plugin.register(self)
        after = self._bucket_snapshot()

        added: dict[str, list[str]] = {}
        for bucket, after_map in after.items():
            before_map = before[bucket]
            new_keys = sorted(k for k, oid in after_map.items() if before_map.get(k) != oid)
            if new_keys:
                added[bucket] = new_keys
                for k in new_keys:
                    prev_owner = self._owners.get((bucket, k))
                    if prev_owner and prev_owner != manifest.plugin_id:
                        report.add_error(
                            f"Capability collision on {bucket}:'{k}' "
                            f"(already owned by '{prev_owner}')"
                        )
                    self._owners[(bucket, k)] = manifest.plugin_id
        report.registered = added

        if manifest.provides.is_declared():
            for bucket in before:
                declared = set(getattr(manifest.provides, bucket))
                actual = set(added.get(bucket, []))
                for missing in sorted(declared - actual):
                    report.add_error(f"Declared {bucket}:'{missing}' was not registered")
                for extra in sorted(actual - declared):
                    report.add_warning(f"Registered undeclared {bucket}:'{extra}'")

        self.plugins[manifest.plugin_id] = plugin
        self.manifests[manifest.plugin_id] = manifest
        self.alignments[manifest.plugin_id] = report
        return report

    def validate_all_alignments(self) -> dict[str, AlignmentReport]:
        """Run cross-plugin dependency alignment (plugins, types, traits) after registration."""
        for pid, manifest in self.manifests.items():
            report = self.alignments.setdefault(pid, AlignmentReport(plugin_id=pid))
            for req_plugin in manifest.requires.plugins:
                if req_plugin not in self.plugins:
                    report.add_error(f"Requires plugin '{req_plugin}' which is not loaded")
            for req_type in manifest.requires.types:
                if self.types.get(req_type) is None:
                    report.add_error(f"Requires data type '{req_type}' which is not registered")
            for req_trait in manifest.requires.traits:
                if req_trait not in CORE_TRAIT_MODELS:
                    report.add_error(f"Requires unknown core trait '{req_trait}'")
        return self.alignments

    def summary(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pid, p in self.plugins.items():
            manifest = self.manifests.get(pid) or p.get_manifest()
            report = self.alignments.get(pid)
            out.append(
                {
                    "plugin_id": pid,
                    "name": manifest.name,
                    "version": manifest.version,
                    "description": manifest.description,
                    "author": manifest.author,
                    "license": manifest.license,
                    "tags": manifest.tags,
                    "group": manifest.group,
                    "default_permissions": [perm.value for perm in p.default_permissions],
                    "manifest": manifest.model_dump(mode="json"),
                    "alignment": report.to_dict() if report else None,
                }
            )
        return out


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
