"""Phase 3 tests: declarative subprocess isolation and signed remote RPC plugins."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestServer
from pydantic import ValidationError

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    PluginEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import (
    BridgePlugin,
    ContextProvider,
    EventSink,
    TargetPoller,
)
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.remote_rpc import sign_remote_rpc_headers
from edbridge.core.security import encode_standard_webhook_secret
from edbridge.core.targets import Target
from edbridge.sdk.remote_server import create_remote_plugin_app


class _InMemoryRemoteDemoPlugin(BridgePlugin):
    """Demo plugin hosted via create_remote_plugin_app() for remote RPC tests."""

    plugin_id = "remote_demo"
    version = "1.0.0"
    manifest = PluginManifest(
        plugin_id="remote_demo",
        name="Remote Demo Plugin",
        version="1.0.0",
        description="Remote RPC test plugin",
        provides=PluginProvides(
            pollers=["remote_src"],
            providers=["remote_enricher"],
            sinks=["remote_sink"],
        ),
    )

    def __init__(self) -> None:
        self.received: list[OutboundMessage] = []
        self.initialized_settings: dict[str, Any] = {}

    async def initialize(self, ctx: PluginContext) -> None:
        self.initialized_settings = dict(ctx.settings)

    def register(self, registry: PluginRegistry) -> None:
        plugin = self

        class _Poller(TargetPoller):
            async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
                _ = force
                return [
                    InternalEvent(
                        event_type="demo.ping",
                        source_id=target.plugin,
                        target_id=target.target_id,
                        data={
                            "title": f"Hello from {target.settings.get('label', 'remote')}",
                        },
                    )
                ]

        class _Provider(ContextProvider):
            async def enrich(self, event: InternalEvent) -> InternalEvent:
                prefix = plugin.initialized_settings.get("prefix", "enriched")
                return event.model_copy(
                    update={
                        "context": {
                            **event.context,
                            "remote_enricher": {"note": f"{prefix}:{event.target_id}"},
                        }
                    }
                )

        class _Sink(EventSink):
            async def send(
                self,
                message: OutboundMessage,
                *,
                destination_id: str,
                settings: dict[str, Any],
                events: list[InternalEvent] | None = None,
            ) -> DeliveryReceipt:
                _ = (settings, events)
                plugin.received.append(message)
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_id=f"rem-{len(plugin.received)}",
                )

        registry.register_poller("remote_src", _Poller())
        registry.register_provider("remote_enricher", _Provider())
        registry.register_sink("remote_sink", _Sink())


_SUBPROCESS_PLUGIN_SOURCE = '''
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, ContextProvider, EventSink, TargetPoller
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target


class SubprocessDemoPlugin(BridgePlugin):
    plugin_id = "sub_demo"
    version = "0.2.0"
    manifest = PluginManifest(
        plugin_id="sub_demo",
        name="Subprocess Demo Plugin",
        version="0.2.0",
        description="Declarative subprocess test plugin",
        provides=PluginProvides(
            pollers=["sub_src"],
            providers=["sub_enricher"],
            sinks=["sub_sink"],
        ),
    )

    def __init__(self) -> None:
        self.out_file: str = ""

    async def initialize(self, ctx: PluginContext) -> None:
        self.out_file = str(ctx.settings.get("out_file", ""))

    def register(self, registry: PluginRegistry) -> None:
        plugin = self

        class _Poller(TargetPoller):
            async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
                _ = force
                return [
                    InternalEvent(
                        event_type="sub.ping",
                        source_id=target.plugin,
                        target_id=target.target_id,
                        data={"title": f"Subprocess says {target.settings.get('word', 'hi')}"},
                    )
                ]

        class _Provider(ContextProvider):
            async def enrich(self, event: InternalEvent) -> InternalEvent:
                return event.model_copy(
                    update={
                        "context": {
                            **event.context,
                            "sub_enricher": {"note": f"isolated:{event.target_id}"},
                        }
                    }
                )

        class _Sink(EventSink):
            async def send(
                self,
                message: OutboundMessage,
                *,
                destination_id: str,
                settings: dict[str, Any],
                events: list[InternalEvent] | None = None,
            ) -> DeliveryReceipt:
                _ = events
                if plugin.out_file:
                    with Path(plugin.out_file).open("a", encoding="utf-8") as fh:
                        fh.write(
                            json.dumps(
                                {
                                    "title": message.title,
                                    "description": message.description,
                                    "dest": settings.get("channel", ""),
                                }
                            )
                            + "\\n"
                        )
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_id="sub-1",
                )

        registry.register_poller("sub_src", _Poller())
        registry.register_provider("sub_enricher", _Provider())
        registry.register_sink("sub_sink", _Sink())
'''


def test_config_validation_for_distributed_isolation() -> None:
    with pytest.raises(ValidationError):
        PluginEntryConfig(enabled=True, isolation="remote")
    with pytest.raises(ValidationError):
        PluginEntryConfig(enabled=True, isolation="subprocess", timeout_seconds=0.1)
    # Disabled remote plugin without endpoint is permitted
    disabled = PluginEntryConfig(enabled=False, isolation="remote")
    assert disabled.isolation == "remote"


@pytest.mark.asyncio
async def test_declarative_subprocess_isolation_in_config(tmp_path: Path) -> None:
    plugin_file = tmp_path / "sub_demo_plugin.py"
    plugin_file.write_text(_SUBPROCESS_PLUGIN_SOURCE, encoding="utf-8")
    out_file = tmp_path / "sub_sink_out.jsonl"

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "sub.db"),
            delivery_retry_enabled=False,
        ),
        plugins={
            "sub_demo": PluginEntryConfig(
                enabled=True,
                isolation="subprocess",
                spec=str(plugin_file),
                settings={"out_file": str(out_file)},
            )
        },
        targets={
            "t_sub": TargetEntryConfig(plugin="sub_src", settings={"word": "ok"}),
        },
        destinations={
            "d_sub": DestinationEntryConfig(plugin="sub_sink", settings={"channel": "ops"}),
        },
        templates={
            "tpl_sub": {
                "name": "Sub Template",
                "title": "{{data.title}}",
                "body": "{{context.sub_enricher.note}}",
            }
        },
        routes={
            "r_sub": RouteEntryConfig(
                mode="manual",
                action="poll",
                poll_targets=["t_sub"],
                enrichers=["sub_enricher"],
                formatter="tpl_sub",
                destinations=["d_sub"],
            )
        },
    )

    app = BridgeApp(cfg, discover_entrypoints=False)
    try:
        await app.startup(start_sources=True, start_interfaces=False)
        listed = {p["plugin_id"]: p for p in app.list_plugins()}
        assert "sub_demo" in listed
        assert listed["sub_demo"]["isolation"] == "subprocess"
        assert listed["sub_demo"]["enabled"] is True

        health = await app.check_health()
        assert health["ok"] is True
        assert health["plugins"]["sub_demo"]["ok"] is True

        result = await app.trigger_route("r_sub")
        assert len(result.receipts) == 1
        assert result.receipts[0].success is True

        lines = out_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["title"] == "Subprocess says ok"
        assert rec["description"] == "isolated:t_sub"
        assert rec["dest"] == "ops"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_remote_rpc_plugin_end_to_end_signed_and_replay_protected(
    tmp_path: Path,
) -> None:
    secret = encode_standard_webhook_secret("a1b2c3d4e5f60718293a4b5c6d7e8f90")
    demo_plugin = _InMemoryRemoteDemoPlugin()
    remote_app = create_remote_plugin_app(demo_plugin, webhook_secret=secret)

    server = TestServer(remote_app)
    await server.start_server()
    rpc_url = str(server.make_url("/rpc"))
    app: BridgeApp | None = None
    try:
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "remote.db"),
                delivery_retry_enabled=False,
            ),
            plugins={
                "remote_demo": PluginEntryConfig(
                    enabled=True,
                    isolation="remote",
                    endpoint=rpc_url,
                    webhook_secret=secret,
                    settings={"prefix": "remote_ok"},
                )
            },
            targets={
                "t_rem": TargetEntryConfig(plugin="remote_src", settings={"label": "cluster-a"}),
            },
            destinations={
                "d_rem": DestinationEntryConfig(plugin="remote_sink", settings={"tag": "d_rem"}),
            },
            templates={
                "tpl_rem": {
                    "name": "Remote Template",
                    "title": "{{data.title}}",
                    "body": "{{context.remote_enricher.note}}",
                }
            },
            routes={
                "r_rem": RouteEntryConfig(
                    mode="manual",
                    action="poll",
                    poll_targets=["t_rem"],
                    enrichers=["remote_enricher"],
                    formatter="tpl_rem",
                    destinations=["d_rem"],
                )
            },
        )

        app = BridgeApp(cfg, discover_entrypoints=False)
        await app.startup(start_sources=True, start_interfaces=False)

        listed = {p["plugin_id"]: p for p in app.list_plugins()}
        assert "remote_demo" in listed
        assert listed["remote_demo"]["isolation"] == "remote"
        assert listed["remote_demo"]["endpoint"] == rpc_url
        assert listed["remote_demo"]["trust"]["status"] == "remote_signed"

        health = await app.check_health()
        assert health["ok"] is True
        assert health["plugins"]["remote_demo"]["ok"] is True

        result = await app.trigger_route("r_rem")
        assert len(result.receipts) == 1
        assert result.receipts[0].success is True
        assert len(demo_plugin.received) == 1
        assert demo_plugin.received[0].title == "Hello from cluster-a"
        assert demo_plugin.received[0].description == "remote_ok:t_rem"

        # Verify server rejects tampered signatures and replayed webhook-ids
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 99, "method": "plugin.health", "params": {}}
        ).encode("utf-8")
        signed_headers = {
            "Content-Type": "application/json",
            **sign_remote_rpc_headers(secret, body, webhook_id="rpc_replay_test_1"),
        }
        tampered_headers = dict(signed_headers)
        tampered_headers["webhook-signature"] = "v1,AAAAAAAAAAAAAAAA"

        async with aiohttp.ClientSession() as client:
            async with client.post(rpc_url, data=body, headers=tampered_headers) as r_bad:
                assert r_bad.status == 401
            async with client.post(rpc_url, data=body, headers=signed_headers) as r_first:
                assert r_first.status == 200
            async with client.post(rpc_url, data=body, headers=signed_headers) as r_replay:
                assert r_replay.status == 401
    finally:
        if app is not None:
            await app.shutdown()
        await server.close()


@pytest.mark.asyncio
async def test_remote_plugin_ssrf_strict_trust_and_fault_isolation(tmp_path: Path) -> None:
    secret = encode_standard_webhook_secret("0123456789abcdef0123456789abcdef")
    demo_plugin = _InMemoryRemoteDemoPlugin()
    remote_app = create_remote_plugin_app(demo_plugin, webhook_secret=secret)

    server = TestServer(remote_app)
    await server.start_server()
    rpc_url = str(server.make_url("/rpc"))
    try:
        # Case A: auth_mode="remote" blocks loopback 127.0.0.1 via SSRF policy without crashing
        cfg_ssrf = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "ssrf.db"),
                delivery_retry_enabled=False,
            ),
            interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
            plugins={
                "remote_demo": PluginEntryConfig(
                    enabled=True,
                    isolation="remote",
                    endpoint=rpc_url,
                    webhook_secret=secret,
                )
            },
        )
        app_ssrf = BridgeApp(cfg_ssrf, discover_entrypoints=False)
        try:
            await app_ssrf.startup(start_sources=False, start_interfaces=False)
            listed = {p["plugin_id"]: p for p in app_ssrf.list_plugins()}
            assert "remote_demo" in listed
            assert listed["remote_demo"]["isolation"] == "remote"
            assert listed["remote_demo"]["blocked"] is True
            assert listed["remote_demo"]["trust"]["status"] == "remote_error"
            assert "remote_demo" not in app_ssrf.registry.plugins
        finally:
            await app_ssrf.shutdown()

        # Case B: plugin_trust_mode="strict" blocks unsigned remote plugin before probing
        cfg_strict = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "strict.db"),
                plugin_trust_mode="strict",
                delivery_retry_enabled=False,
            ),
            plugins={
                "remote_unsigned_demo": PluginEntryConfig(
                    enabled=True,
                    isolation="remote",
                    endpoint=rpc_url,
                    webhook_secret="",
                )
            },
        )
        app_strict = BridgeApp(cfg_strict, discover_entrypoints=False)
        try:
            await app_strict.startup(start_sources=False, start_interfaces=False)
            listed = {p["plugin_id"]: p for p in app_strict.list_plugins()}
            assert listed["remote_unsigned_demo"]["blocked"] is True
            assert listed["remote_unsigned_demo"]["trust"]["status"] == "remote_unsigned"
        finally:
            await app_strict.shutdown()

        # Case C: explicit network.allowed_hosts permits connecting to the local TestServer
        cfg_allowed = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "allowed.db"),
                delivery_retry_enabled=False,
                network=OutboundNetworkPolicy(allowed_hosts=["127.0.0.1"]),
            ),
            interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
            plugins={
                "remote_demo": PluginEntryConfig(
                    enabled=True,
                    isolation="remote",
                    endpoint=rpc_url,
                    webhook_secret=secret,
                )
            },
        )
        app_allowed = BridgeApp(cfg_allowed, discover_entrypoints=False)
        try:
            await app_allowed.startup(start_sources=False, start_interfaces=False)
            health = await app_allowed.check_health()
            assert health["ok"] is True
            assert health["plugins"]["remote_demo"]["ok"] is True
        finally:
            await app_allowed.shutdown()
    finally:
        await server.close()
