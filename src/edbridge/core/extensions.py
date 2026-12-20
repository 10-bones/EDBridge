"""Abstract Extension packaging system (starter suites & server bundles).

Extensions are purely declarative manifests sitting on top of the plugin-agnostic core:
they bundle default plugins, optional configurable plugins, user input prompts,
pre-packaged destination/server groups, starter card templates, and campaigns — with
no component mandatory.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from edbridge.core.config import BridgeConfig

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


class ExtensionField(BaseModel):
    """Input field collected from the user when applying or configuring an extension."""

    key: str
    label: str
    env_var: str = ""
    secret: bool = False
    required: bool = False
    default: str = ""
    placeholder: str = ""
    help_text: str = ""
    for_plugin: str = ""  # Optional plugin_id this input relates to


class ExtensionPluginSpec(BaseModel):
    """A plugin bundled or offered as an optional integration inside an extension."""

    plugin_id: str
    label: str = ""
    description: str = ""
    enabled_by_default: bool = True
    mandatory: bool = False
    permissions: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


class ExtensionTargetPreset(BaseModel):
    """Optional pre-configured target scaffolded when conditions are satisfied."""

    target_id: str
    plugin: str
    label: str = ""
    description: str = ""
    require_plugin: str = ""
    require_inputs: list[str] = Field(default_factory=list)
    require_flag: str = ""  # Optional boolean option key (e.g. "enable_edmc_relay")
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


class ExtensionDestinationPreset(BaseModel):
    """Optional pre-configured destination scaffolded when its required inputs are provided."""

    destination_id: str
    plugin: str
    category: str = ""
    label: str = ""
    description: str = ""
    require_plugin: str = ""
    require_inputs: list[str] = Field(default_factory=list)
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)


class ExtensionGroupPreset(BaseModel):
    """Pre-packaged server/destination bundle grouping any active destinations from this pack."""

    group_id: str
    name: str
    category: str = "messaging"
    description: str = ""
    destinations: list[str] = Field(default_factory=list)


class ExtensionFlag(BaseModel):
    """Optional boolean toggle exposed in an extension's preferences."""

    key: str
    label: str
    description: str = ""
    default: bool = False
    for_plugin: str = ""


class ExtensionManifest(BaseModel):
    """Declarative bundle of plugins, presets, server groups, templates, and campaigns."""

    extension_id: str
    name: str
    kind: Literal["game_suite", "server_bundle", "workflow_pack"] = "game_suite"
    version: str = "0.1.0"
    description: str = ""
    author: str = "ED-Bridge Contributors"
    tags: list[str] = Field(default_factory=list)
    default_plugins: list[ExtensionPluginSpec] = Field(default_factory=list)
    optional_plugins: list[ExtensionPluginSpec] = Field(default_factory=list)
    flags: list[ExtensionFlag] = Field(default_factory=list)
    inputs: list[ExtensionField] = Field(default_factory=list)
    targets: list[ExtensionTargetPreset] = Field(default_factory=list)
    destinations: list[ExtensionDestinationPreset] = Field(default_factory=list)
    destination_groups: list[ExtensionGroupPreset] = Field(default_factory=list)
    templates: dict[str, dict[str, Any]] = Field(default_factory=dict)
    campaigns: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def all_plugin_specs(self) -> list[ExtensionPluginSpec]:
        return [*self.default_plugins, *self.optional_plugins]


def _substitute(obj: Any, values: dict[str, str]) -> Any:
    """Recursively substitute ``{{key}}`` tokens in extension preset payloads."""
    if isinstance(obj, str):
        return _TOKEN_RE.sub(lambda m: values.get(m.group(1), ""), obj)
    if isinstance(obj, list):
        return [_substitute(item, values) for item in obj]
    if isinstance(obj, dict):
        return {k: _substitute(v, values) for k, v in obj.items()}
    return obj


def _deep_merge_missing(base: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in defaults.items():
        if k not in out or out[k] in ("", None):
            out[k] = copy.deepcopy(v)
        elif isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge_missing(out[k], v)
    return out


class ExtensionRegistry:
    """Stores built-in and drop-in ExtensionManifests and applies them cleanly to config."""

    def __init__(self, manifests: list[ExtensionManifest] | None = None) -> None:
        self._extensions: dict[str, ExtensionManifest] = {}
        for m in manifests or []:
            self.register(m)

    def register(self, manifest: ExtensionManifest) -> None:
        self._extensions[manifest.extension_id] = manifest

    def get(self, extension_id: str) -> ExtensionManifest | None:
        return self._extensions.get(extension_id)

    def load_directory(self, directory: Path) -> int:
        """Load drop-in `.yaml` / `.yml` / `.json` extension manifests from ``directory``."""
        if not directory.is_dir():
            return 0
        loaded = 0
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in (".yaml", ".yml", ".json"):
                continue
            try:
                raw_text = path.read_text(encoding="utf-8")
                data = (
                    json.loads(raw_text)
                    if path.suffix.lower() == ".json"
                    else yaml.safe_load(raw_text)
                )
                if isinstance(data, dict):
                    manifest = ExtensionManifest.model_validate(data)
                    self.register(manifest)
                    loaded += 1
            except Exception:
                logger.exception("Failed to load extension manifest from %s", path)
        return loaded

    def describe_all(
        self, config: BridgeConfig, loaded_plugins: set[str]
    ) -> list[dict[str, Any]]:
        """Return manifests enriched with live enabled/installed status from current config."""
        out: list[dict[str, Any]] = []
        for ext in self._extensions.values():
            plugin_states: dict[str, dict[str, Any]] = {}
            for spec in ext.all_plugin_specs():
                pcfg = config.plugins.get(spec.plugin_id)
                is_loaded = spec.plugin_id in loaded_plugins
                is_enabled = pcfg.enabled if pcfg is not None else is_loaded
                plugin_states[spec.plugin_id] = {
                    "loaded": is_loaded,
                    "enabled": is_enabled,
                    "configured": pcfg is not None,
                }
            active_targets = [
                t.target_id for t in ext.targets if t.target_id in config.targets
            ]
            active_dests = [
                d.destination_id
                for d in ext.destinations
                if d.destination_id in config.destinations
            ]
            active_groups = [
                g.group_id
                for g in ext.destination_groups
                if g.group_id in config.destination_groups
            ]
            active_templates = [tid for tid in ext.templates if tid in config.templates]
            active_campaigns = [cid for cid in ext.campaigns if cid in config.campaigns]
            default_ready = all(
                plugin_states.get(p.plugin_id, {}).get("enabled", False)
                for p in ext.default_plugins
            )
            installed = bool(
                (ext.default_plugins and default_ready)
                or active_targets
                or active_dests
                or active_groups
            )
            out.append(
                {
                    **ext.model_dump(mode="json"),
                    "status": {
                        "installed": installed,
                        "plugins": plugin_states,
                        "active_targets": active_targets,
                        "active_destinations": active_dests,
                        "active_groups": active_groups,
                        "active_templates": active_templates,
                        "active_campaigns": active_campaigns,
                    },
                }
            )
        return out

    def apply(
        self,
        extension_id: str,
        raw_config: dict[str, Any],
        *,
        plugin_enabled: dict[str, bool] | None = None,
        inputs: dict[str, str] | None = None,
        flags: dict[str, bool] | None = None,
        include_templates: bool = True,
        include_campaigns: bool = True,
        overwrite_existing: bool = False,
        generated_tokens: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
        """Apply an extension preset to ``raw_config`` without clobbering existing setup.

        Returns ``(updated_raw_config, env_updates, summary)``.
        """
        ext = self._extensions.get(extension_id)
        if ext is None:
            raise KeyError(f"Unknown extension '{extension_id}'")

        updated = copy.deepcopy(raw_config)
        env_updates: dict[str, str] = {}
        provided_inputs: dict[str, str] = {}
        for fld in ext.inputs:
            raw_val = (inputs or {}).get(fld.key, "")
            val = str(raw_val).strip() if raw_val is not None else ""
            if not val and fld.default:
                val = fld.default
            if val:
                provided_inputs[fld.key] = val
                if fld.env_var:
                    env_updates[fld.env_var] = val

        # Allow generated tokens (e.g. ingest token) to be referenced via {{key}} or ${KEY}
        subst_values = {**(generated_tokens or {}), **provided_inputs}

        active_flags: dict[str, bool] = {}
        for flg in ext.flags:
            if flags and flg.key in flags:
                active_flags[flg.key] = bool(flags[flg.key])
            else:
                active_flags[flg.key] = flg.default

        plugins_sec = updated.setdefault("plugins", {})
        enabled_map: dict[str, bool] = {}
        enabled_plugins: list[str] = []
        disabled_plugins: list[str] = []

        for spec in ext.all_plugin_specs():
            if plugin_enabled is not None and spec.plugin_id in plugin_enabled:
                want = bool(plugin_enabled[spec.plugin_id])
            else:
                existing_p = plugins_sec.get(spec.plugin_id)
                if isinstance(existing_p, dict) and "enabled" in existing_p:
                    want = bool(existing_p["enabled"])
                else:
                    want = spec.enabled_by_default
            enabled_map[spec.plugin_id] = want
            cur = plugins_sec.get(spec.plugin_id)
            if not isinstance(cur, dict):
                cur = {}
            cur["enabled"] = want
            if spec.permissions and "permissions" not in cur:
                cur["permissions"] = list(spec.permissions)
            if spec.settings:
                cur_settings = cur.get("settings") if isinstance(cur.get("settings"), dict) else {}
                spec_settings = _substitute(spec.settings, subst_values)
                cur["settings"] = (
                    {**cur_settings, **spec_settings}
                    if overwrite_existing
                    else _deep_merge_missing(cur_settings, spec_settings)
                )
            plugins_sec[spec.plugin_id] = cur
            (enabled_plugins if want else disabled_plugins).append(spec.plugin_id)

        # Targets
        targets_sec = updated.setdefault("targets", {})
        added_targets: list[str] = []
        for t in ext.targets:
            if t.require_plugin and not enabled_map.get(t.require_plugin, True):
                continue
            if t.require_flag and not active_flags.get(t.require_flag, False):
                continue
            if any(not provided_inputs.get(req) for req in t.require_inputs):
                continue
            if t.target_id in targets_sec and not overwrite_existing:
                continue
            settings_resolved = _substitute(t.settings, subst_values)
            targets_sec[t.target_id] = {
                "plugin": t.plugin,
                "enabled": t.enabled,
                "tags": list(t.tags),
                "settings": settings_resolved,
            }
            if generated_tokens:
                serialized = json.dumps(settings_resolved)
                for tk, tv in generated_tokens.items():
                    if tk.isupper() and tv and f"${{{tk}}}" in serialized:
                        env_updates.setdefault(tk, tv)
            added_targets.append(t.target_id)

        # Destinations
        dests_sec = updated.setdefault("destinations", {})
        added_dests: list[str] = []
        for d in ext.destinations:
            if d.require_plugin and not enabled_map.get(d.require_plugin, True):
                continue
            if any(not provided_inputs.get(req) for req in d.require_inputs):
                continue
            if d.destination_id in dests_sec and not overwrite_existing:
                continue
            entry: dict[str, Any] = {
                "plugin": d.plugin,
                "enabled": d.enabled,
                "settings": _substitute(d.settings, subst_values),
            }
            if d.category:
                entry["category"] = d.category
            dests_sec[d.destination_id] = entry
            added_dests.append(d.destination_id)

        # Destination groups (only include destinations that actually exist now)
        groups_sec = updated.setdefault("destination_groups", {})
        added_groups: list[str] = []
        for g in ext.destination_groups:
            members = [did for did in g.destinations if did in dests_sec]
            if not members:
                continue
            if g.group_id in groups_sec and not overwrite_existing:
                # Merge newly added member destinations into existing group
                existing_members = list(groups_sec[g.group_id].get("destinations") or [])
                for m in members:
                    if m not in existing_members:
                        existing_members.append(m)
                groups_sec[g.group_id]["destinations"] = existing_members
            else:
                groups_sec[g.group_id] = {
                    "name": g.name,
                    "category": g.category,
                    "description": g.description,
                    "destinations": members,
                }
            added_groups.append(g.group_id)

        # Starter templates
        added_templates: list[str] = []
        if include_templates and ext.templates:
            tpls_sec = updated.setdefault("templates", {})
            for tid, tpl_body in ext.templates.items():
                if tid in tpls_sec and not overwrite_existing:
                    continue
                tpls_sec[tid] = copy.deepcopy(tpl_body)
                added_templates.append(tid)

        # Starter campaigns
        added_campaigns: list[str] = []
        if include_campaigns and ext.campaigns:
            camps_sec = updated.setdefault("campaigns", {})
            for cid, cbody in ext.campaigns.items():
                if cid in camps_sec and not overwrite_existing:
                    continue
                cdata = copy.deepcopy(cbody)
                # Keep enrichers unless their matching plugin was explicitly disabled
                if "default_enrichers" in cdata and "enrichers" not in cdata:
                    cdata["enrichers"] = cdata.pop("default_enrichers")
                if "enrichers" in cdata:
                    cdata["enrichers"] = [
                        e for e in cdata["enrichers"] if enabled_map.get(e, True)
                    ]
                camps_sec[cid] = cdata
                added_campaigns.append(cid)

        summary = {
            "extension_id": ext.extension_id,
            "enabled_plugins": enabled_plugins,
            "disabled_plugins": disabled_plugins,
            "added_targets": added_targets,
            "added_destinations": added_dests,
            "added_groups": added_groups,
            "added_templates": added_templates,
            "added_campaigns": added_campaigns,
            "env_keys_updated": sorted(env_updates.keys()),
        }
        return updated, env_updates, summary
