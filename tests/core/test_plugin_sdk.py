"""Tests for the published ED-Bridge Plugin SDK (edbridge.sdk) and contract enforcement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import edbridge.sdk as sdk
from edbridge.core.app import BridgeApp
from edbridge.core.config import AppSettings, BridgeConfig
from edbridge.interfaces.cli.main import cli
from edbridge.plugins import get_builtin_plugins
from edbridge.sdk import (
    PLUGIN_API_VERSION,
    BridgePlugin,
    DeliveryReceipt,
    EventSink,
    InternalEvent,
    OutboundMessage,
    Permission,
    PluginAlignmentError,
    PluginContext,
    PluginManifest,
    PluginProvides,
    PluginRegistry,
)
from edbridge.sdk.testing import verify_plugin_contract


class _GoodSink(EventSink):
    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        return DeliveryReceipt(destination_id=destination_id, success=True)


def test_sdk_public_exports_are_complete() -> None:
    assert sdk.PLUGIN_API_VERSION == "1.0"
    for name in sdk.__all__:
        assert hasattr(sdk, name), f"Missing public export '{name}' in edbridge.sdk"


async def test_all_builtin_plugins_pass_public_contract() -> None:
    for plugin in get_builtin_plugins():
        res = await verify_plugin_contract(
            plugin, require_manifest=True, allow_warnings=False
        )
        assert res.ok, f"Built-in plugin '{plugin.plugin_id}' failed contract: {res.errors}"


def test_registry_enforces_abc_types_and_api_version() -> None:
    reg = PluginRegistry()
    with pytest.raises(TypeError):
        reg.register_plugin("not-a-plugin")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        reg.register_sink("bad.sink", object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        reg.register_poller("bad.poller", object())  # type: ignore[arg-type]

    class _FutureApiPlugin(BridgePlugin):
        plugin_id = "future_plug"
        api_version = "2.0"
        manifest = PluginManifest(
            plugin_id="future_plug",
            name="Future",
            version="1.0.0",
            api_version="2.0",
            description="Targets unsupported major API.",
            provides=PluginProvides(sinks=["future.sink"]),
        )

        async def initialize(self, ctx: PluginContext) -> None:
            pass

        def register(self, registry: PluginRegistry) -> None:
            registry.register_sink("future.sink", _GoodSink())

    with pytest.raises(PluginAlignmentError) as exc_info:
        reg.register_plugin_with_alignment(
            _FutureApiPlugin(),
            granted_permissions=set(),
            settings={},
            require_manifest=True,
            strict=True,
        )
    assert "api_version" in str(exc_info.value)


async def test_bridge_app_blocks_start_for_misaligned_plugin() -> None:
    started = False

    class _NoManifestPlugin(BridgePlugin):
        plugin_id = "no_manifest"
        api_version = "9.0"

        async def initialize(self, ctx: PluginContext) -> None:
            pass

        def register(self, registry: PluginRegistry) -> None:
            pass

        async def start(self) -> None:
            nonlocal started
            started = True

    cfg = BridgeConfig(app=AppSettings(database_path=":memory:"))
    app = BridgeApp(cfg, plugins=[_NoManifestPlugin()])
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        assert started is False
        assert not app.registry.alignments["no_manifest"].ok
    finally:
        await app.shutdown()


def test_cli_verify_plugin_builtins_and_file(tmp_path: Path) -> None:
    runner = CliRunner()

    # 1. All built-in plugins pass
    res_all = runner.invoke(cli, ["verify-plugin", "--all-builtins", "--strict"])
    assert res_all.exit_code == 0, res_all.output
    data_all = json.loads(res_all.output)
    assert len(data_all) == len(get_builtin_plugins())
    assert all(item["ok"] for item in data_all)

    # 2. Valid third-party drop-in plugin file passes
    good_file = tmp_path / "good_plugin.py"
    good_file.write_text(
        f"""from edbridge.sdk import (
    PLUGIN_API_VERSION,
    BridgePlugin,
    PluginContext,
    PluginManifest,
    PluginRegistry,
)

class GoodCommunityPlugin(BridgePlugin):
    plugin_id = "community_good"
    api_version = PLUGIN_API_VERSION
    manifest = PluginManifest(
        plugin_id="community_good",
        name="Community Good",
        version="0.1.0",
        api_version="{PLUGIN_API_VERSION}",
        description="Conforming community plugin.",
    )

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        pass
""",
        encoding="utf-8",
    )
    res_good = runner.invoke(cli, ["verify-plugin", str(good_file), "--strict"])
    assert res_good.exit_code == 0, res_good.output
    assert json.loads(res_good.output)["ok"] is True

    # 3. Missing manifest fails with non-zero exit code
    bad_file = tmp_path / "bad_plugin.py"
    bad_file.write_text(
        """from edbridge.sdk import BridgePlugin, PluginContext, PluginRegistry

class MissingManifestPlugin(BridgePlugin):
    plugin_id = "community_bad"

    async def initialize(self, ctx: PluginContext) -> None:
        pass

    def register(self, registry: PluginRegistry) -> None:
        pass
""",
        encoding="utf-8",
    )
    res_bad = runner.invoke(cli, ["verify-plugin", str(bad_file)])
    assert res_bad.exit_code == 1
    body_bad = json.loads(res_bad.output)
    assert body_bad["ok"] is False
    assert any("manifest" in e.lower() for e in body_bad["errors"])


async def test_verify_plugin_catches_invalid_health_and_schema() -> None:
    class _SloppyPlugin(BridgePlugin):
        plugin_id = "sloppy"
        default_permissions = (Permission.STATE_READ,)
        manifest = PluginManifest(
            plugin_id="sloppy",
            name="Sloppy",
            version="0.1.0",
            description="Returns bad schema and health.",
        )

        async def initialize(self, ctx: PluginContext) -> None:
            pass

        def register(self, registry: PluginRegistry) -> None:
            pass

        def config_schemas(self) -> dict[str, Any]:
            return {"invalid_key": {}}

        async def health_check(self) -> dict[str, Any]:
            return {"healthy": True}

    res = await verify_plugin_contract(_SloppyPlugin)
    assert not res.ok
    joined = " | ".join(res.errors)
    assert "config_schemas()" in joined
    assert "health_check()" in joined
