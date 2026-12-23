"""Plugin discovery and capability registry."""

from __future__ import annotations

import ast
import importlib.abc
import importlib.machinery
import importlib.util
import logging
import re
import sys
import threading
from importlib import metadata
from pathlib import Path
from typing import Any

from edbridge import __version__
from edbridge.core.interfaces import (
    PLUGIN_API_VERSION,
    SUPPORTED_PLUGIN_API_MAJORS,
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
from edbridge.core.manifest import (
    AlignmentReport,
    DestinationFormatSpec,
    PluginAlignmentError,
    PluginManifest,
    parse_api_version,
    parse_semver,
)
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
        if not isinstance(plugin, BridgePlugin):
            raise TypeError(f"Plugin must subclass BridgePlugin, got {type(plugin).__name__}")
        self.plugins[plugin.plugin_id] = plugin

    def register_source(self, target_type: str, source: EventSource) -> None:
        if not isinstance(source, EventSource):
            raise TypeError(f"Source '{target_type}' must subclass EventSource")
        self.sources[target_type] = source

    def register_ingestor(self, source_type: str, ingestor: EventIngestor) -> None:
        if not isinstance(ingestor, EventIngestor):
            raise TypeError(f"Ingestor '{source_type}' must subclass EventIngestor")
        self.ingestors[source_type] = ingestor

    def register_poller(self, target_type: str, poller: TargetPoller) -> None:
        if not isinstance(poller, TargetPoller):
            raise TypeError(f"Poller '{target_type}' must subclass TargetPoller")
        self.pollers[target_type] = poller

    def register_provider(self, name: str, provider: ContextProvider) -> None:
        if not isinstance(provider, ContextProvider):
            raise TypeError(f"ContextProvider '{name}' must subclass ContextProvider")
        self.providers[name] = provider

    def register_filter(self, name: str, event_filter: EventFilter) -> None:
        if not isinstance(event_filter, EventFilter):
            raise TypeError(f"EventFilter '{name}' must subclass EventFilter")
        self.filters[name] = event_filter

    def register_formatter(self, name: str, formatter: MessageFormatter) -> None:
        if not isinstance(formatter, MessageFormatter):
            raise TypeError(f"Formatter '{name}' must subclass MessageFormatter")
        self.formatters[name] = formatter

    def register_sink(self, destination_type: str, sink: EventSink) -> None:
        if not isinstance(sink, EventSink):
            raise TypeError(f"Sink '{destination_type}' must subclass EventSink")
        self.sinks[destination_type] = sink

    def register_mutation_sink(self, destination_type: str, sink: MutationSink) -> None:
        if not isinstance(sink, MutationSink):
            raise TypeError(f"MutationSink '{destination_type}' must subclass MutationSink")
        self.mutation_sinks[destination_type] = sink

    def register_type(self, descriptor: TypeDescriptor) -> None:
        if not isinstance(descriptor, TypeDescriptor):
            raise TypeError("Type descriptor must be a TypeDescriptor instance")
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

    def destination_formats(self) -> dict[str, DestinationFormatSpec]:
        """Collect all manifest-declared DestinationFormatSpecs keyed by sink type."""
        out: dict[str, DestinationFormatSpec] = {}
        for manifest in self.manifests.values():
            for sink_type, spec in manifest.destination_formats.items():
                out[sink_type] = spec
        return out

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
        require_manifest: bool = False,
        strict: bool = False,
    ) -> AlignmentReport:
        """Register a plugin and validate its manifest & public interface contract."""
        if not isinstance(plugin, BridgePlugin):
            raise TypeError(f"Plugin must subclass BridgePlugin, got {type(plugin).__name__}")
        manifest = plugin.get_manifest()
        report = AlignmentReport(plugin_id=manifest.plugin_id)

        if require_manifest and plugin.manifest is None:
            report.add_error(
                "Plugin must declare an explicit 'manifest = PluginManifest(...)' class attribute"
            )

        if manifest.plugin_id != plugin.plugin_id:
            report.add_error(
                f"Manifest plugin_id '{manifest.plugin_id}' does not match '{plugin.plugin_id}'"
            )

        try:
            major, _minor = parse_api_version(manifest.api_version)
            if major not in SUPPORTED_PLUGIN_API_MAJORS:
                report.add_error(
                    f"Unsupported plugin api_version '{manifest.api_version}' "
                    f"(host supports {PLUGIN_API_VERSION})"
                )
        except ValueError as exc:
            report.add_error(str(exc))

        if plugin.api_version != manifest.api_version:
            report.add_error(
                f"Plugin api_version '{plugin.api_version}' does not match manifest "
                f"api_version '{manifest.api_version}'"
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

        if manifest.plugin_id in self.plugins and self.plugins[manifest.plugin_id] is not plugin:
            report.add_error(
                f"Plugin ID collision: '{manifest.plugin_id}' is already registered"
            )
            self.alignments[manifest.plugin_id] = report
            if strict:
                raise PluginAlignmentError(manifest.plugin_id, report.errors)
            return report

        before = self._bucket_snapshot()
        saved_buckets = {
            "sources": dict(self.sources),
            "ingestors": dict(self.ingestors),
            "pollers": dict(self.pollers),
            "providers": dict(self.providers),
            "filters": dict(self.filters),
            "formatters": dict(self.formatters),
            "sinks": dict(self.sinks),
            "mutation_sinks": dict(self.mutation_sinks),
            "types": dict(self.types._types),
            "owners": dict(self._owners),
        }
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

        # Every EventSink must declare destination format requirements in manifest metadata
        registered_sinks = sorted(set(added.get("sinks", [])) | set(manifest.provides.sinks))
        for sink_type in registered_sinks:
            if sink_type not in manifest.destination_formats:
                msg = (
                    f"Sink '{sink_type}' is missing required DestinationFormatSpec in "
                    "manifest.destination_formats"
                )
                if strict:
                    report.add_error(msg)
                else:
                    report.add_warning(f"{msg} (will attempt live query fallback)")

        if not report.ok:
            # Roll back capability buckets so misaligned or colliding plugins cannot hijack sinks
            self.sources = saved_buckets["sources"]  # type: ignore[assignment]
            self.ingestors = saved_buckets["ingestors"]  # type: ignore[assignment]
            self.pollers = saved_buckets["pollers"]  # type: ignore[assignment]
            self.providers = saved_buckets["providers"]  # type: ignore[assignment]
            self.filters = saved_buckets["filters"]  # type: ignore[assignment]
            self.formatters = saved_buckets["formatters"]  # type: ignore[assignment]
            self.sinks = saved_buckets["sinks"]  # type: ignore[assignment]
            self.mutation_sinks = saved_buckets["mutation_sinks"]  # type: ignore[assignment]
            self.types._types = saved_buckets["types"]  # type: ignore[assignment]
            self._owners = saved_buckets["owners"]  # type: ignore[assignment]
            self.manifests.setdefault(manifest.plugin_id, manifest)
            self.alignments[manifest.plugin_id] = report
            if strict:
                raise PluginAlignmentError(manifest.plugin_id, report.errors)
            return report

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
                    "api_version": manifest.api_version,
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


class _SourceOnlyLoader(importlib.machinery.SourceFileLoader):
    """Compiles Python plugin source directly without reading or writing ``.pyc`` bytecode."""

    def get_code(self, fullname: str) -> Any:
        source = self.get_source(fullname)
        if source is None:
            return None
        return compile(source, self.get_filename(fullname), "exec", dont_inherit=True)


_MOD_NAME_RE = re.compile(r"[^0-9A-Za-z_]")


def _sanitize_module_name(raw: str) -> str:
    cleaned = _MOD_NAME_RE.sub("_", raw)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    return cleaned


def _evict_module_tree(root_name: str) -> None:
    prefix = f"{root_name}."
    stale = [k for k in list(sys.modules) if k == root_name or k.startswith(prefix)]
    for key in stale:
        sys.modules.pop(key, None)


def _has_symlink_within(root: Path, target: Path) -> bool:
    """Return True if ``target`` or any parent between ``root`` and ``target`` is a symlink."""
    cur = target
    while True:
        if cur.is_symlink():
            return True
        if cur == root or cur.parent == cur:
            return False
        cur = cur.parent


class _PackSourceOnlyFinder(importlib.abc.MetaPathFinder):
    """Singleton MetaPathFinder serving multi-file plugin pack submodules via ``_SourceOnlyLoader``.

    Installed ahead of ``PathFinder`` so relative/package imports inside loaded Bridge Packs never
    read or write ``__pycache__`` / ``.pyc`` bytecode and stay strictly contained inside the pack.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._roots: dict[str, Path] = {}

    def register_package(self, pkg_name: str, pkg_dir: Path) -> None:
        with self._lock:
            self._roots[pkg_name] = pkg_dir.resolve()
            if self not in sys.meta_path:
                sys.meta_path.insert(0, self)

    def unregister_package(self, pkg_name: str) -> None:
        with self._lock:
            self._roots.pop(pkg_name, None)

    def unregister_prefix(self, module_prefix: str) -> None:
        prefix = f"{_sanitize_module_name(module_prefix)}_"
        with self._lock:
            stale = [k for k in self._roots if k.startswith(prefix)]
            for key in stale:
                self._roots.pop(key, None)
        for key in stale:
            _evict_module_tree(key)

    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> importlib.machinery.ModuleSpec | None:
        with self._lock:
            matched_pkg = ""
            matched_root: Path | None = None
            for pkg_name, pkg_root in self._roots.items():
                if (fullname == pkg_name or fullname.startswith(f"{pkg_name}.")) and len(
                    pkg_name
                ) > len(matched_pkg):
                    matched_pkg = pkg_name
                    matched_root = pkg_root
        if matched_root is None:
            return None

        if fullname == matched_pkg:
            candidate = matched_root / "__init__.py"
            is_subpkg = True
        else:
            rel_parts = fullname[len(matched_pkg) + 1 :].split(".")
            bad_part = any(
                not part or part in (".", "..") or "/" in part or "\\" in part
                for part in rel_parts
            )
            if bad_part:
                return None
            pkg_candidate = matched_root.joinpath(*rel_parts, "__init__.py")
            mod_candidate = matched_root.joinpath(*rel_parts[:-1], f"{rel_parts[-1]}.py")
            if pkg_candidate.is_file():
                candidate = pkg_candidate
                is_subpkg = True
            elif mod_candidate.is_file():
                candidate = mod_candidate
                is_subpkg = False
            else:
                return None

        if not candidate.is_file() or _has_symlink_within(matched_root, candidate):
            return None
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(matched_root):
            return None

        loader = _SourceOnlyLoader(fullname, str(resolved))
        return importlib.util.spec_from_file_location(
            fullname,
            resolved,
            loader=loader,
            submodule_search_locations=[str(resolved.parent)] if is_subpkg else None,
        )


_PACK_SOURCE_FINDER = _PackSourceOnlyFinder()


def inspect_plugin_ids_from_file(file_path: Path) -> list[str]:
    """Statically inspect ``plugin_id = "..."`` class attributes via AST without executing code."""
    ids: list[str] = []
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except Exception:
        return ids
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "plugin_id"
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                        and stmt.value.value.strip()
                    ):
                        val = stmt.value.value.strip()
                        if val not in ids:
                            ids.append(val)
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "plugin_id"
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
                and stmt.value.value.strip()
            ):
                val = stmt.value.value.strip()
                if val not in ids:
                    ids.append(val)
    return ids


def load_plugin_classes_from_file(
    file_path: Path, *, module_prefix: str = "edbridge_ext"
) -> list[type[BridgePlugin]]:
    """Load all concrete ``BridgePlugin`` subclasses (with non-empty ``plugin_id``) from a file.

    Supports both single-file plugins (e.g. ``plugin.py``) and multi-file plugin packages
    (``<pkg>/__init__.py``) using source-only compilation with zero ``.pyc`` bytecode reads/writes.
    """
    if file_path.is_symlink():
        raise ValueError(f"Refusing to load symlinked plugin file '{file_path}'")
    resolved = file_path.resolve()
    is_package = resolved.name == "__init__.py"
    if is_package:
        mod_name = _sanitize_module_name(f"{module_prefix}_{resolved.parent.name}")
        _PACK_SOURCE_FINDER.register_package(mod_name, resolved.parent)
    else:
        mod_name = _sanitize_module_name(
            f"{module_prefix}_{resolved.parent.name}_{resolved.stem}"
        )

    _evict_module_tree(mod_name)
    loader = _SourceOnlyLoader(mod_name, str(resolved))
    spec = importlib.util.spec_from_file_location(
        mod_name,
        resolved,
        loader=loader,
        submodule_search_locations=[str(resolved.parent)] if is_package else None,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load Python module from {resolved}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        _evict_module_tree(mod_name)
        raise
    return [
        attr
        for attr in vars(module).values()
        if isinstance(attr, type)
        and issubclass(attr, BridgePlugin)
        and attr is not BridgePlugin
        and getattr(attr, "plugin_id", None)
    ]


def discover_directory_plugin_files(plugins_dir: Path) -> list[Path]:
    """Enumerate drop-in ``<plugins_dir>/<name>/plugin.py`` entry files without executing them."""
    entries: list[Path] = []
    if not plugins_dir.is_dir():
        return entries
    for child in sorted(plugins_dir.iterdir()):
        if not child.is_dir() or child.is_symlink() or child.name.startswith((".", "_")):
            continue
        if child.name.endswith(".disabled"):
            continue
        entry = child / "plugin.py"
        if entry.is_file() and not entry.is_symlink():
            entries.append(entry)
    return entries


def discover_directory_plugins(plugins_dir: Path) -> list[type[BridgePlugin]]:
    """Load drop-in BridgePlugin classes from ``<plugins_dir>/<name>/plugin.py``.

    Enables third-party plugins on frozen Windows binaries / Docker without a venv.
    """
    found: list[type[BridgePlugin]] = []
    for entry in discover_directory_plugin_files(plugins_dir):
        try:
            found.extend(load_plugin_classes_from_file(entry, module_prefix="edbridge_ext"))
        except Exception:
            logger.exception("Failed to load drop-in plugin from '%s'", entry)
    return found
