"""Tests for HTTP Control API, ingest endpoints, Web UI, and CLI."""

from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import (
    BridgePlugin,
    EventIngestor,
    EventSink,
    MessageFormatter,
    TargetPoller,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app


class _Poller(TargetPoller):
    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        return [
            InternalEvent(
                event_type="demo.snap",
                source_id="demo",
                target_id=target.target_id,
                data={"force": force},
            )
        ]


class _Fmt(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [OutboundMessage(title="Hello", description=event.event_type)]


class _Sink(EventSink):
    def __init__(self) -> None:
        self.count = 0

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        self.count += 1
        return DeliveryReceipt(destination_id=destination_id, success=True, external_message_id="1")


class _Ingest(EventIngestor):
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        self.received.append(payload)
        return {"accepted": len(payload.get("events", [])), "target_id": target.target_id}


class _DemoPlugin(BridgePlugin):
    plugin_id = "demo"
    default_permissions = (Permission.EVENT_PUBLISH,)

    def __init__(self) -> None:
        self.sink = _Sink()
        self.ingestor = _Ingest()

    async def initialize(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_poller("demo.poll", _Poller())
        registry.register_formatter("demo.fmt", _Fmt())
        registry.register_sink("demo.sink", self.sink)
        registry.register_ingestor("demo.edmc", self.ingestor)


async def test_http_control_and_ingest_api(tmp_path: Path) -> None:
    plugin = _DemoPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "http.db")),
        targets={
            "t1": TargetEntryConfig(plugin="demo.poll"),
            "edmc1": TargetEntryConfig(plugin="demo.edmc", settings={"ingest_token": "ing-tok"}),
        },
        destinations={"d1": DestinationEntryConfig(plugin="demo.sink")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual", targets=["t1"], formatter="demo.fmt", destinations=["d1"]
            )
        },
    )
    bridge = BridgeApp(cfg, plugins=[plugin])
    await bridge.startup()
    web_app = create_web_app(bridge, api_token="ctrl-tok", ui_enabled=True)

    async with TestClient(TestServer(web_app)) as client:
        # UI page is served (compiled React Studio or fallback HTML)
        ui_resp = await client.get("/")
        assert ui_resp.status == 200
        assert "ed-bridge" in (await ui_resp.text()).lower()

        # Control auth enforced
        assert (await client.get("/api/v1/status")).status == 401
        headers = {"Authorization": "Bearer ctrl-tok"}
        st = await client.get("/api/v1/status", headers=headers)
        assert st.status == 200
        assert (await st.json())["running"] is True

        # Trigger dry-run then live
        dry = await client.post(
            "/api/v1/routes/r1/trigger", json={"dry_run": True}, headers=headers
        )
        assert dry.status == 200
        assert (await dry.json())["status"] == "dry_run"
        assert plugin.sink.count == 0

        live = await client.post("/api/v1/routes/r1/trigger", json={}, headers=headers)
        assert live.status == 200
        assert (await live.json())["status"] == "ok"
        assert plugin.sink.count == 1

        # Pause / resume
        assert (await client.post("/api/v1/routes/r1/pause", headers=headers)).status == 200
        assert (await client.post("/api/v1/routes/r1/resume", headers=headers)).status == 200

        # Ingest ping & events
        assert (await client.get("/api/v1/ingest/ping?source=demo.edmc")).status == 401
        ing_headers = {"Authorization": "Bearer ing-tok"}
        ping = await client.get("/api/v1/ingest/ping?source=demo.edmc", headers=ing_headers)
        assert ping.status == 200
        assert (await ping.json())["protocol_version"] == 1

        post = await client.post(
            "/api/v1/ingest/events",
            json={"source": "demo.edmc", "events": [{"event_id": "a"}]},
            headers=ing_headers,
        )
        assert post.status == 200
        assert (await post.json())["accepted"] == 1
        assert len(plugin.ingestor.received) == 1

    await bridge.shutdown()


def test_cli_validate_and_plugins() -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["validate", "--config", "config.example.yaml"])
    assert res.exit_code == 0, res.output
    assert "OK: ed-bridge" in res.output


def test_cli_remote_trigger_and_history_url_encode_route_id() -> None:
    from unittest.mock import patch

    calls: list[tuple[str, str]] = []

    def _fake_remote_request(
        method: str,
        remote_url: str,
        path: str,
        *,
        token: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append((method, path))
        return {"ok": True, "history": []}

    runner = CliRunner()
    with patch("edbridge.interfaces.cli.main._remote_request", side_effect=_fake_remote_request):
        r1 = runner.invoke(
            cli, ["trigger", "ops/a&b?c=1", "--remote", "http://127.0.0.1:8765"]
        )
        assert r1.exit_code == 0, r1.output
        r2 = runner.invoke(
            cli,
            [
                "history",
                "--route",
                "ops/a&b?c=1",
                "--limit",
                "5",
                "--remote",
                "http://127.0.0.1:8765",
            ],
        )
        assert r2.exit_code == 0, r2.output

    assert calls[0] == ("POST", "/api/v1/routes/ops%2Fa%26b%3Fc%3D1/trigger")
    assert calls[1] == ("GET", "/api/v1/history?limit=5&route_id=ops%2Fa%26b%3Fc%3D1")
