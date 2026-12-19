"""Official conformance test harness for ED-Bridge plugins.

Community plugin authors can call ``await verify_plugin_contract(MyPlugin)`` inside
their pytest suites or invoke ``edbridge verify-plugin path/to/plugin.py`` in CI.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from edbridge.core.bus import EventBus
from edbridge.core.interfaces import PLUGIN_API_VERSION, BridgePlugin
from edbridge.core.permissions import (
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.registry import PluginRegistry
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.timers import TimerService


class ContractCheckResult(BaseModel):
    """Structured outcome of verifying a plugin against the public BridgePlugin contract."""

    ok: bool = True
    plugin_id: str = ""
    api_version: str = PLUGIN_API_VERSION
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    alignment: dict[str, Any] | None = None

    def fail(self, message: str) -> None:
        self.errors.append(message)
        self.ok = False


def load_plugin_from_spec(spec: str) -> type[BridgePlugin]:
    """Load a ``BridgePlugin`` subclass from ``module.path:ClassName`` or a ``.py`` file path."""
    cleaned = spec.strip()
    if ":" in cleaned and not Path(cleaned).exists():
        mod_name, _, attr_name = cleaned.partition(":")
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, attr_name)
        if not (isinstance(cls, type) and issubclass(cls, BridgePlugin)):
            raise TypeError(f"'{spec}' is not a BridgePlugin subclass")
        return cls

    file_path = Path(cleaned)
    if file_path.is_dir():
        file_path = file_path / "plugin.py"
    if not file_path.is_file():
        raise FileNotFoundError(f"Plugin file not found: {file_path}")

    mod_name = f"edbridge_verify_{file_path.stem}"
    mod_spec = importlib.util.spec_from_file_location(mod_name, file_path)
    if mod_spec is None or mod_spec.loader is None:
        raise ImportError(f"Unable to load Python module from {file_path}")
    module = importlib.util.module_from_spec(mod_spec)
    sys.modules[mod_name] = module
    mod_spec.loader.exec_module(module)

    candidates = [
        attr
        for attr in vars(module).values()
        if isinstance(attr, type)
        and issubclass(attr, BridgePlugin)
        and attr is not BridgePlugin
        and getattr(attr, "plugin_id", None)
    ]
    if not candidates:
        raise ValueError(f"No BridgePlugin subclass with plugin_id found in {file_path}")
    return candidates[0]


async def verify_plugin_contract(
    plugin_or_cls: BridgePlugin | type[BridgePlugin],
    *,
    settings: dict[str, Any] | None = None,
    require_manifest: bool = True,
    allow_warnings: bool = True,
) -> ContractCheckResult:
    """Run full public BridgePlugin Interface v1.0 conformance checks on a plugin."""
    result = ContractCheckResult()

    if isinstance(plugin_or_cls, type):
        if not issubclass(plugin_or_cls, BridgePlugin):
            result.fail(f"{plugin_or_cls.__name__} does not subclass BridgePlugin")
            return result
        try:
            plugin = plugin_or_cls()
        except Exception as exc:
            result.fail(f"Zero-arg __init__() failed: {exc}")
            return result
    elif isinstance(plugin_or_cls, BridgePlugin):
        plugin = plugin_or_cls
    else:
        result.fail(f"Expected BridgePlugin instance or class, got {type(plugin_or_cls).__name__}")
        return result

    pid = getattr(plugin, "plugin_id", "")
    if not isinstance(pid, str) or not pid.strip():
        result.fail("Plugin must define a non-empty string 'plugin_id'")
        return result
    result.plugin_id = pid
    result.api_version = str(getattr(plugin, "api_version", ""))

    # Validate manifest presence and fields
    try:
        manifest = plugin.get_manifest()
    except Exception as exc:
        result.fail(f"get_manifest() raised: {exc}")
        return result

    if require_manifest and plugin.manifest is None:
        result.fail("Plugin must declare an explicit 'manifest = PluginManifest(...)' attribute")
    if not manifest.description.strip():
        result.warnings.append("manifest.description is empty")

    # Isolated runtime sandbox
    state = StateStore(":memory:")
    await state.initialize()
    bus = EventBus()
    await bus.start()
    timers = TimerService()
    targets = TargetRegistry()
    registry = PluginRegistry()

    perms: set[Permission] = set(plugin.default_permissions) | set(manifest.required_permissions)
    guard = PermissionGuard(pid, list(perms))
    ctx = PluginContext(
        plugin_id=pid,
        settings=dict(settings or {}),
        guard=guard,
        state=ScopedState(guard, state),
        bus=ScopedEventBus(guard, bus),
        timers=ScopedTimers(guard, timers),
        logger=logging.getLogger(f"edbridge.verify.{pid}"),
        targets=targets,
    )

    try:
        # 1. initialize()
        try:
            await plugin.initialize(ctx)
        except Exception as exc:
            result.fail(f"initialize(ctx) raised: {exc}")
            return result

        # 2. register() + alignment contract
        try:
            report = registry.register_plugin_with_alignment(
                plugin,
                granted_permissions=perms,
                settings=ctx.settings,
                require_manifest=require_manifest,
            )
            registry.validate_all_alignments()
        except Exception as exc:
            result.fail(f"register() / alignment raised: {exc}")
            return result

        result.alignment = report.to_dict()
        for err in report.errors:
            result.fail(f"alignment: {err}")
        for warn in report.warnings:
            result.warnings.append(f"alignment: {warn}")

        # 3. config_schemas() contract
        try:
            schemas = plugin.config_schemas()
            if not isinstance(schemas, dict):
                result.fail("config_schemas() must return a dict")
            else:
                unknown = set(schemas.keys()) - {"plugin", "targets", "destinations"}
                if unknown:
                    result.fail(f"config_schemas() has invalid top-level keys: {sorted(unknown)}")
        except Exception as exc:
            result.fail(f"config_schemas() raised: {exc}")

        # 4. Optional hooks type checks
        try:
            dt = plugin.default_targets()
            if not isinstance(dt, list) or not all(isinstance(t, Target) for t in dt):
                result.fail("default_targets() must return list[Target]")
        except Exception as exc:
            result.fail(f"default_targets() raised: {exc}")

        try:
            ds = plugin.data_source_status()
            if ds is not None and not isinstance(ds, dict):
                result.fail("data_source_status() must return dict | None")
        except Exception as exc:
            result.fail(f"data_source_status() raised: {exc}")

        try:
            ac = plugin.active_context()
            if ac is not None and not isinstance(ac, dict):
                result.fail("active_context() must return dict | None")
        except Exception as exc:
            result.fail(f"active_context() raised: {exc}")

        try:
            bc = plugin.bootstrap_config()
            if bc is not None and not isinstance(bc, dict):
                result.fail("bootstrap_config() must return dict | None")
        except Exception as exc:
            result.fail(f"bootstrap_config() raised: {exc}")

        try:
            sc = plugin.setup_contributions({})
            if not isinstance(sc, dict):
                result.fail("setup_contributions() must return dict")
        except Exception as exc:
            result.fail(f"setup_contributions() raised: {exc}")

        try:
            mt = plugin.match_analyzed_target(
                {"url": "https://example.invalid/test", "host": "example.invalid", "path": "/test"}
            )
            if mt is not None and not isinstance(mt, dict):
                result.fail("match_analyzed_target() must return dict | None")
        except Exception as exc:
            result.fail(f"match_analyzed_target() raised: {exc}")

        # 5. health_check() contract
        try:
            hc = await plugin.health_check()
            if not isinstance(hc, dict) or not isinstance(hc.get("ok"), bool):
                result.fail("health_check() must return a dict with boolean 'ok' key")
        except Exception as exc:
            result.fail(f"health_check() raised: {exc}")

        # 6. start() / stop() lifecycle
        try:
            await plugin.start()
        except Exception as exc:
            result.fail(f"start() raised: {exc}")
        finally:
            try:
                await plugin.stop()
            except Exception as exc:
                result.fail(f"stop() raised: {exc}")

        if not allow_warnings and result.warnings:
            for w in result.warnings:
                result.fail(f"strict warning: {w}")
        return result
    finally:
        timers.cancel_owner(pid)
        bus.unsubscribe_owner(pid)
        await timers.stop_all()
        await bus.stop()
        await state.close()
