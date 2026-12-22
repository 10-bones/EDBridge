"""End-to-end core engine tests using only mock plugins (zero domain coupling)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    RouteFilterConfig,
    TargetEntryConfig,
)
from edbridge.core.events import (
    DeliveryReceipt,
    InternalEvent,
    OutboundMessage,
)
from edbridge.core.interfaces import (
    BridgePlugin,
    ContextProvider,
    EventIngestor,
    EventSink,
    MessageFormatter,
    TargetPoller,
)
from edbridge.core.permissions import Permission, PermissionDeniedError, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target


class _MockPoller(TargetPoller):
    def __init__(self) -> None:
        self.changed = False

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        if not force and not self.changed:
            return []
        self.changed = False
        return [
            InternalEvent(
                event_type="mock.snapshot",
                source_id="mock",
                target_id=target.target_id,
                data={"value": 42},
            )
        ]


class _MockEnricher(ContextProvider):
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        if self.fail:
            raise RuntimeError("enricher boom")
        event.context["mock"] = {"extra": "enriched"}
        return event


class _MockFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        extra = event.context.get("mock", {}).get("extra", "")
        return [OutboundMessage(title=f"single:{event.event_type}", description=extra)]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [OutboundMessage(title=f"batch:{len(events)}")]


class _MockSink(EventSink):
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, OutboundMessage, list[InternalEvent] | None]] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        if self.fail:
            raise RuntimeError("sink boom")
        self.sent.append((destination_id, message, events))
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=f"m-{len(self.sent)}",
            updated=message.post_mode == "update_or_create",
        )


class _MockIngestor(EventIngestor):
    def __init__(self, plugin: "_MockPlugin") -> None:
        self._plugin = plugin

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        opts = payload.get("options", {})
        for item in payload.get("events", []):
            ev = InternalEvent(
                event_id=item["id"],
                event_type=item["type"],
                source_id="mock.ingest",
                target_id=target.target_id,
                data=item.get("data", {}),
                metadata={
                    "auto_post": opts.get("auto_post", True),
                    "auto_record": opts.get("auto_record", False),
                },
            )
            await self._plugin.ctx.bus.publish(ev)
        return {"accepted": len(payload.get("events", []))}


class _MockPlugin(BridgePlugin):
    plugin_id = "mock"
    default_permissions = (
        Permission.TIMER_SPAWN,
        Permission.EVENT_PUBLISH,
        Permission.STATE_READ,
        Permission.STATE_WRITE,
    )

    def __init__(self) -> None:
        self.ctx: Any = None
        self.poller = _MockPoller()
        self.enricher = _MockEnricher()
        self.bad_enricher = _MockEnricher(fail=True)
        self.formatter = _MockFormatter()
        self.sink = _MockSink()
        self.bad_sink = _MockSink(fail=True)
        self.recorder_sink = _MockSink()
        self.spawned_timer_id: str | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_poller("mock.target", self.poller)
        registry.register_provider("mock.enrich", self.enricher)
        registry.register_provider("mock.bad_enrich", self.bad_enricher)
        registry.register_formatter("mock.fmt", self.formatter)
        registry.register_sink("mock.sink", self.sink)
        registry.register_sink("mock.bad_sink", self.bad_sink)
        registry.register_sink("mock.recorder", self.recorder_sink)
        registry.register_ingestor("mock.ingest", _MockIngestor(self))

    async def start(self) -> None:
        async def _noop() -> None:
            pass

        if self.ctx.guard.has(Permission.TIMER_SPAWN):
            self.spawned_timer_id = self.ctx.timers.spawn_interval("mock_hb", 60.0, _noop)


async def test_bridge_app_routes_debounce_dryrun_ingest_and_cleanup(tmp_path: Path) -> None:
    plugin = _MockPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "bridge.db")),
        targets={
            "t_poll": TargetEntryConfig(plugin="mock.target"),
            "t_edmc": TargetEntryConfig(
                plugin="mock.ingest", settings={"ingest_token": "secret-123"}
            ),
        },
        destinations={
            "d_ok": DestinationEntryConfig(plugin="mock.sink"),
            "d_bad": DestinationEntryConfig(plugin="mock.bad_sink"),
            "d_rec": DestinationEntryConfig(plugin="mock.recorder"),
        },
        routes={
            "r_live": RouteEntryConfig(
                mode="event_driven",
                targets=["t_edmc"],
                filters=RouteFilterConfig(event_types=["mock.ping"]),
                enrichers=["mock.bad_enrich", "mock.enrich"],
                formatter="mock.fmt",
                destinations=["d_ok", "d_bad"],
                post_mode="update_or_create",
                update_key="status:{target_id}",
            ),
            "r_debounce": RouteEntryConfig(
                mode="event_driven",
                debounce_seconds=0.05,
                targets=["t_edmc"],
                filters=RouteFilterConfig(event_types=["mock.burst"]),
                formatter="mock.fmt",
                destinations=["d_ok"],
            ),
            "r_record": RouteEntryConfig(
                mode="event_driven",
                targets=["t_edmc"],
                filters=RouteFilterConfig(event_types=["mock.ping"]),
                formatter="mock.fmt",
                destinations=["d_rec"],
                is_recorder=True,
            ),
            "r_poll": RouteEntryConfig(
                mode="timed",
                action="poll",
                interval_seconds=3600,
                only_if_changed=True,
                targets=["t_poll"],
                formatter="mock.fmt",
                destinations=["d_ok"],
            ),
            "r_digest": RouteEntryConfig(
                mode="timed",
                action="digest",
                interval_seconds=3600,
                targets=["t_edmc"],
                filters=RouteFilterConfig(event_types=["mock.dig"]),
                formatter="mock.fmt",
                destinations=["d_ok"],
            ),
        },
    )

    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup()
    try:
        assert plugin.spawned_timer_id is not None

        # 1. Invalid ingest token rejected
        with pytest.raises(PermissionError):
            await app.ingest_events("mock.ingest", "wrong", {"events": []})

        # 2. Ingest with auto_post=True, auto_record=False -> posts (partial), skips recorder
        await app.ingest_events(
            "mock.ingest",
            "secret-123",
            {
                "options": {"auto_post": True, "auto_record": False},
                "events": [{"id": "e1", "type": "mock.ping"}],
            },
        )
        await app.bus.drain()
        assert len(plugin.sink.sent) == 1
        assert plugin.sink.sent[0][1].description == "enriched"
        assert plugin.sink.sent[0][1].update_key == "status:t_edmc"
        assert len(plugin.recorder_sink.sent) == 0

        # 3. Ingest with auto_post=False, auto_record=True -> skips post, runs recorder
        await app.ingest_events(
            "mock.ingest",
            "secret-123",
            {
                "options": {"auto_post": False, "auto_record": True},
                "events": [{"id": "e2", "type": "mock.ping"}],
            },
        )
        await app.bus.drain()
        assert len(plugin.sink.sent) == 1
        assert len(plugin.recorder_sink.sent) == 1

        # 4. Debounced batch coalescing
        await app.ingest_events(
            "mock.ingest",
            "secret-123",
            {
                "events": [
                    {"id": "b1", "type": "mock.burst"},
                    {"id": "b2", "type": "mock.burst"},
                    {"id": "b3", "type": "mock.burst"},
                ]
            },
        )
        await app.bus.drain()
        for _ in range(100):
            if plugin.sink.sent and plugin.sink.sent[-1][1].title == "batch:3":
                break
            await asyncio.sleep(0.02)
        assert plugin.sink.sent[-1][1].title == "batch:3"

        # 5. Timed poll: force=False skips when unchanged, force=True dry_run previews
        res_skip = await app.trigger_route("r_poll", force=False)
        assert res_skip.status == "skipped"
        count_before = len(plugin.sink.sent)
        res_dry = await app.trigger_route("r_poll", force=True, dry_run=True)
        assert res_dry.status == "dry_run"
        assert len(res_dry.preview) == 1
        assert len(plugin.sink.sent) == count_before

        # 6. Timed digest buffer flush
        await app.ingest_events(
            "mock.ingest",
            "secret-123",
            {"events": [{"id": "d1", "type": "mock.dig"}, {"id": "d2", "type": "mock.dig"}]},
        )
        await app.bus.drain()
        res_dig = await app.trigger_route("r_digest")
        assert res_dig.status == "ok"
        assert plugin.sink.sent[-1][1].title == "batch:2"
    finally:
        await app.shutdown()

    assert app.list_timers() == []


async def test_plugin_without_timer_permission_is_blocked(tmp_path: Path) -> None:
    plugin = _MockPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "perm.db")),
        plugins={"mock": PluginEntryConfig(enabled=True, permissions=[Permission.EVENT_PUBLISH])},
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup()
    try:

        async def _noop() -> None:
            pass

        with pytest.raises(PermissionDeniedError):
            plugin.ctx.timers.spawn_interval("nope", 5, _noop)
    finally:
        await app.shutdown()
