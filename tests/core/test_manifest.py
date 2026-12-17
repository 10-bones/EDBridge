"""Tests for PluginManifest validation and registration-time alignment checks."""

from typing import Any

import pytest

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import PluginManifest, PluginProvides, PluginRequires
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.plugins import get_builtin_plugins


class _DummySink(EventSink):
    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        return DeliveryReceipt(destination_id=destination_id, success=True)


class _AlignedPlugin(BridgePlugin):
    plugin_id = "alpha"
    manifest = PluginManifest(
        plugin_id="alpha",
        name="Alpha",
        version="1.0.0",
        required_permissions=[Permission.STATE_READ],
        provides=PluginProvides(sinks=["shared.sink"]),
        requires=PluginRequires(traits=["progress"]),
    )

    async def initialize(self, ctx: PluginContext) -> None:
        pass

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("shared.sink", _DummySink())


class _BrokenPlugin(BridgePlugin):
    plugin_id = "beta"
    manifest = PluginManifest(
        plugin_id="beta",
        name="Beta",
        version="1.0.0",
        min_core_version="9.9.9",
        required_permissions=[Permission.TIMER_SPAWN],
        provides=PluginProvides(sinks=["missing.sink", "shared.sink"]),
        requires=PluginRequires(plugins=["ghost_plugin"], traits=["not_a_trait"]),
    )

    async def initialize(self, ctx: PluginContext) -> None:
        pass

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("shared.sink", _DummySink())
        registry.register_sink("surprise.sink", _DummySink())


def test_manifest_rejects_bad_slug_and_semver() -> None:
    with pytest.raises(ValueError):
        PluginManifest(plugin_id="Bad-Slug", name="Bad")
    with pytest.raises(ValueError):
        PluginManifest(plugin_id="good", name="Good", version="not-semver")


def test_registration_time_alignment_catches_errors_and_collisions() -> None:
    reg = PluginRegistry()
    r_alpha = reg.register_plugin_with_alignment(
        _AlignedPlugin(), granted_permissions={Permission.STATE_READ}, settings={}
    )
    assert r_alpha.ok

    r_beta = reg.register_plugin_with_alignment(
        _BrokenPlugin(), granted_permissions=set(), settings={}
    )
    reg.validate_all_alignments()
    assert not r_beta.ok
    joined = " | ".join(r_beta.errors)
    assert "min_core_version" in joined or "9.9.9" in joined
    assert "Missing required permission" in joined
    assert "missing.sink" in joined
    assert "collision" in joined.lower()
    assert "ghost_plugin" in joined
    assert "not_a_trait" in joined
    assert any("surprise.sink" in w for w in r_beta.warnings)


async def test_all_builtin_plugins_align_cleanly() -> None:
    from edbridge.core.app import BridgeApp
    from edbridge.core.config import AppSettings, BridgeConfig, PluginEntryConfig

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        plugins={"raven_colonial": PluginEntryConfig(settings={"poll_interval_seconds": 0})},
    )
    app = BridgeApp(cfg, plugins=get_builtin_plugins())
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        for pid, report in app.registry.alignments.items():
            assert report.ok, f"{pid} alignment errors: {report.errors}"
    finally:
        await app.shutdown()
