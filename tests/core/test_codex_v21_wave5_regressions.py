"""Fault-injection and cancellation regression tests for Codex Astra Wave 5 (EDB-R01–EDB-R18)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    AiConfig,
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    DiscordAppInterfaceConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
    RouteFilterConfig,
)
from edbridge.core.config_manager import ConfigManager
from edbridge.core.events import (
    DeliveryReceipt,
    InternalEvent,
    MessageAction,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.interfaces import BridgePlugin, ContextProvider, EventSink, MessageFormatter
from edbridge.core.net import PolicyEnforcingResolver
from edbridge.core.packs import build_pack_archive
from edbridge.core.permissions import (
    InterfaceContext,
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.state import StateStore
from edbridge.core.targets import TargetRegistry
from edbridge.core.timers import TimerService
from edbridge.interfaces.discord_app.gateway import (
    OP_DISPATCH,
    OP_HELLO,
    OP_IDENTIFY,
    DiscordGatewayClient,
)
from edbridge.interfaces.discord_app.interactions import DiscordInteractionHandler
from edbridge.interfaces.discord_app.interface import DiscordAppInterface
from edbridge.interfaces.http.server import validate_http_deployment_security
from edbridge.plugins.discord.app_sink import DiscordAppSink
from edbridge.plugins.discord.embeds import build_app_message_payload
from edbridge.plugins.discord.webhook import DiscordWebhookSink


class _FakeFormatter(MessageFormatter):
    def __init__(self, *, mutating: bool = False) -> None:
        self.mutating = mutating
        self.seen_snapshots: list[tuple[Any, Any]] = []

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        self.seen_snapshots.append(
            (
                json.loads(json.dumps(event.data)),
                json.loads(json.dumps(event.context)),
            )
        )
        if self.mutating:
            if isinstance(event.data.get("nested"), dict):
                event.data["nested"]["count"] = 999
            if isinstance(event.context.get("meta"), dict):
                event.context["meta"].setdefault("tags", []).append("mutated_fmt")
        return [
            OutboundMessage(
                title=f"Event {event.event_type}",
                description=str(event.data.get("body", "")),
                idempotency_key=event.data.get("idem"),
                post_mode=event.data.get("post_mode", "create"),
                update_key=event.data.get("update_key"),
            )
        ]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [
            OutboundMessage(
                title=f"Digest ({len(events)})",
                description=",".join(e.event_id for e in events),
            )
        ]


class _MutatingEnricher(ContextProvider):
    async def enrich(self, event: InternalEvent) -> InternalEvent:
        if isinstance(event.data.get("nested"), dict):
            event.data["nested"]["count"] = 777
        if isinstance(event.context.get("meta"), dict):
            event.context["meta"].setdefault("tags", []).append("mutated_enricher")
        return event


class _FakeSink(EventSink):
    def __init__(
        self,
        *,
        fail_next: int = 0,
        delay_seconds: float = 0.0,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.calls: list[OutboundMessage] = []
        self.fail_next = fail_next
        self.delay_seconds = delay_seconds
        self.gate = gate
        self.started = started
        self.retry_after_seconds = retry_after_seconds

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.calls.append(message)
        if self.fail_next > 0:
            self.fail_next -= 1
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="transient sink error",
                retry_after_seconds=self.retry_after_seconds,
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=f"ext-{len(self.calls)}",
            disposition="accepted",
        )


def _make_event(
    event_type: str = "demo.alert",
    *,
    event_id: str | None = None,
    data: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> InternalEvent:
    kwargs: dict[str, Any] = {
        "event_type": event_type,
        "source_id": "test",
        "data": data if data is not None else {},
        "context": context if context is not None else {},
    }
    if event_id is not None:
        kwargs["event_id"] = event_id
    return InternalEvent(**kwargs)


def _make_plugin_ctx(state: StateStore, plugin_id: str = "discord") -> PluginContext:
    guard = PermissionGuard(
        plugin_id,
        [Permission.STATE_READ, Permission.STATE_WRITE],
    )
    return PluginContext(
        plugin_id=plugin_id,
        settings={},
        guard=guard,
        state=ScopedState(guard, state),
        bus=ScopedEventBus(guard, EventBus()),
        timers=ScopedTimers(guard, TimerService()),
        logger=logging.getLogger(f"test.{plugin_id}"),
        network_policy=OutboundNetworkPolicy(allow_private_networks=True),
    )


class _FakeBridgePlugin(BridgePlugin):
    plugin_id = "fake"
    shared_sink: _FakeSink = _FakeSink()

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_formatter("fake", _FakeFormatter())
        registry.register_sink("fake.sink", type(self).shared_sink)


def _make_test_ebpack(tmp_path: Path, pack_id: str, version: str) -> bytes:
    pack_dir = tmp_path / f"{pack_id}_{version}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "api_version": "1.0",
        "pack": {
            "pack_id": pack_id,
            "name": f"Demo Pack {version}",
            "version": version,
            "description": f"Synthetic pack {version}",
            "author": "Test Suite",
            "license": "MIT",
        },
        "overrides": {
            "branding": {"app_title": f"Demo {version}"},
        },
    }
    (pack_dir / "bridge-pack.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    out = tmp_path / f"{pack_id}-{version}.ebpack"
    build_pack_archive(pack_dir, out)
    return out.read_bytes()


# ---------------------------------------------------------------------------
# EDB-R02: Buffer preservation on outbox failure & partial fan-out durability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_outbox_insert_preserves_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    bus = EventBus()
    timers = TimerService()
    await bus.start()
    try:
        reg = PluginRegistry()
        reg.register_formatter("fake", _FakeFormatter())
        sink = _FakeSink(fail_next=5)
        reg.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        routes = {
            "r_digest": RouteEntryConfig(
                mode="timed",
                action="digest",
                interval_seconds=3600.0,
                filters=RouteFilterConfig(event_types=["demo.*"]),
                formatter="fake",
                destinations=["d1"],
            )
        }
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)
        sched = RouteScheduler(routes, bus, timers, pipeline, reg, TargetRegistry(), state)
        await sched.start()

        ev1 = _make_event(event_id="ev-buf-1")
        ev2 = _make_event(event_id="ev-buf-2")
        fp = sched._binding_fingerprint("r_digest", routes["r_digest"])
        await state.buffer_event("r_digest", ev1.model_dump_json(), binding_fingerprint=fp)
        await state.buffer_event("r_digest", ev2.model_dump_json(), binding_fingerprint=fp)
        assert await state.count_buffered_events("r_digest") == 2

        async def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("simulated sqlite disk full on outbox insert")

        # Wave 7: the outbox write happens BEFORE any send, atomically with buffer consumption.
        monkeypatch.setattr(state, "enqueue_outbound", _boom)

        res = await sched.trigger_route("r_digest")
        assert res.status == "error"
        assert res.outbox_recorded is False
        # Buffered events MUST NOT be deleted when the durable outbox write failed
        assert await state.count_buffered_events("r_digest") == 2
        # ...and nothing was sent without a durable record
        assert sink.calls == []
        await sched.stop()
    finally:
        await timers.stop_all()
        await bus.stop()
        await state.close()


@pytest.mark.asyncio
async def test_partial_delivery_preserves_unresolved_destination(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    bus = EventBus()
    timers = TimerService()
    await bus.start()
    try:
        reg = PluginRegistry()
        reg.register_formatter("fake", _FakeFormatter())
        sink = _FakeSink()
        reg.register_sink("fake.sink", sink)
        dests = {"d_ok": DestinationEntryConfig(plugin="fake.sink")}
        route_cfg = RouteEntryConfig(
            mode="timed",
            action="digest",
            interval_seconds=3600.0,
            filters=RouteFilterConfig(event_types=["demo.*"]),
            formatter="fake",
            destinations=["d_ok", "d_missing"],
        )

        # Case A: retry_enabled=True -> unknown destination durably dead-lettered
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)
        res = await pipeline.execute(
            "r_partial",
            route_cfg,
            [_make_event(event_id="ev-p1")],
            trigger_mode=TriggerMode.MANUAL,
        )
        assert len(res.receipts) == 2
        by_dest = {r.destination_id: r for r in res.receipts}
        assert by_dest["d_ok"].success is True
        assert by_dest["d_ok"].disposition == "accepted"
        assert by_dest["d_missing"].success is False
        assert by_dest["d_missing"].disposition == "dead_lettered"
        dead = await state.list_delivery_outbox(statuses=["dead_letter"])
        assert len(dead) == 1
        assert dead[0]["destination_id"] == "d_missing"

        # Case B (Wave 7): retry_enabled=False no longer means "not recorded". Every intent
        # is still written to the outbox first, so the unresolved destination is durably
        # dead-lettered and the buffered input is safely consumed.
        pipeline_no_retry = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=False)
        sched = RouteScheduler(
            {"r_partial": route_cfg}, bus, timers, pipeline_no_retry, reg, TargetRegistry(), state
        )
        await sched.start()
        await state.buffer_event(
            "r_partial",
            _make_event(event_id="ev-p2").model_dump_json(),
            binding_fingerprint=sched._binding_fingerprint("r_partial", route_cfg),
        )
        assert await state.count_buffered_events("r_partial") == 1
        flush_res = await sched.trigger_route("r_partial")
        assert flush_res.outbox_recorded is True
        missing = [r for r in flush_res.receipts if r.destination_id == "d_missing"]
        assert [r.disposition for r in missing] == ["dead_lettered"]
        assert len(await state.list_delivery_outbox(statuses=["dead_letter"])) == 2
        assert await state.count_buffered_events("r_partial") == 0
        await sched.stop()
    finally:
        await timers.stop_all()
        await bus.stop()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-R03: Cancellation and failure never produce a false success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_reservation_never_reports_false_success(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        started = asyncio.Event()
        gate = asyncio.Event()
        sink = _FakeSink(started=started, gate=gate)
        reg.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=False)
        msg = OutboundMessage(title="T", description="D", idempotency_key="idem-cancel-mid")

        # Caller A enters sink.send and is cancelled mid-flight -> row becomes uncertain
        task_a = asyncio.create_task(pipeline.deliver_single("d1", msg))
        await started.wait()
        rec_b = await pipeline.deliver_single("d1", msg)
        assert rec_b.success is False  # duplicate caller never sees a false success
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a

        rows = await state.list_delivery_outbox()
        assert [r["status"] for r in rows] == ["uncertain"]

        # Subsequent caller also sees uncertain (never false success) and nothing is resent
        rec_c = await pipeline.deliver_single("d1", msg)
        assert rec_c.success is False
        assert rec_c.disposition == "uncertain"
        assert len(sink.calls) == 0
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_duplicate_caller_observes_owner_failure(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        started = asyncio.Event()
        gate = asyncio.Event()
        sink = _FakeSink(fail_next=1, started=started, gate=gate)
        reg.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=False)
        msg = OutboundMessage(title="T", description="D", idempotency_key="idem-owner-fail")

        task_a = asyncio.create_task(pipeline.deliver_single("d1", msg))
        await started.wait()
        task_b = asyncio.create_task(pipeline.deliver_single("d1", msg))
        await asyncio.sleep(0.02)
        gate.set()

        rec_a, rec_b = await asyncio.gather(task_a, task_b)
        assert len(sink.calls) == 1
        assert rec_a.success is False
        assert "transient sink error" in (rec_a.error or "")
        assert rec_b.success is False
        assert rec_b.delivery_id == rec_a.delivery_id
        # The failure is durable (one dead-letter row), so an operator retry succeeds cleanly
        item, prev = await state.claim_delivery_for_retry(str(rec_a.delivery_id))
        assert item is not None and prev == "dead_letter"
        rec_retry = await pipeline.send_claimed(item)
        assert rec_retry.success is True
        assert len(sink.calls) == 2
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-R04: Post-acceptance message-ID persistence failure does not re-send
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_acceptance_survives_message_id_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: list[str] = []

    async def _webhook_handler(request: web.Request) -> web.Response:
        hits.append(request.method)
        return web.json_response({"id": "wh-msg-100"})

    app = web.Application()
    app.router.add_post("/api/webhooks/1/tok", _webhook_handler)
    server = TestServer(app)
    await server.start_server()

    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        async def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("sqlite busy during set_posted_message")

        monkeypatch.setattr(state, "set_posted_message", _boom)

        async with aiohttp.ClientSession() as session:
            ctx = _make_plugin_ctx(state, "discord")
            sink = DiscordWebhookSink(ctx, session)
            reg = PluginRegistry()
            reg.register_sink("discord.webhook", sink)
            webhook_url = str(server.make_url("/api/webhooks/1/tok"))
            dests = {
                "wh1": DestinationEntryConfig(
                    plugin="discord.webhook",
                    settings={"webhook_url": webhook_url},
                )
            }
            pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)
            msg = OutboundMessage(
                title="Live",
                description="Body",
                post_mode="update_or_create",
                update_key="status-wh",
            )
            rec = await pipeline.deliver_single("wh1", msg, route_id="r1")
            assert rec.success is True
            assert rec.external_message_id == "wh-msg-100"
            assert rec.disposition == "accepted"
            assert hits == ["POST"]
            assert await state.list_delivery_outbox(statuses=["pending", "dead_letter"]) == []
    finally:
        await state.close()
        await server.close()


@pytest.mark.asyncio
async def test_bot_acceptance_survives_message_id_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: list[str] = []

    async def _bot_handler(request: web.Request) -> web.Response:
        hits.append(request.method)
        return web.json_response({"id": "bot-msg-200"})

    app = web.Application()
    app.router.add_post("/api/v10/channels/chan1/messages", _bot_handler)
    server = TestServer(app)
    await server.start_server()

    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        async def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("sqlite busy during set_posted_message")

        monkeypatch.setattr(state, "set_posted_message", _boom)

        async with aiohttp.ClientSession() as session:
            ctx = _make_plugin_ctx(state, "discord")
            sink = DiscordAppSink(ctx, session)
            reg = PluginRegistry()
            reg.register_sink("discord.app", sink)
            api_base = str(server.make_url("/api/v10"))
            dests = {
                "bot1": DestinationEntryConfig(
                    plugin="discord.app",
                    settings={
                        "channel_id": "chan1",
                        "bot_token": "tok-test",
                        "api_base_url": api_base,
                    },
                )
            }
            pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)
            msg = OutboundMessage(
                title="Live",
                description="Body",
                post_mode="update_or_create",
                update_key="status-bot",
            )
            rec = await pipeline.deliver_single("bot1", msg, route_id="r1")
            assert rec.success is True
            assert rec.external_message_id == "bot-msg-200"
            assert rec.disposition == "accepted"
            assert hits == ["POST"]
            assert await state.list_delivery_outbox(statuses=["pending", "dead_letter"]) == []
    finally:
        await state.close()
        await server.close()


# ---------------------------------------------------------------------------
# EDB-R05: Per-(destination, update_key) ordering — newest content always wins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_live_update_cannot_overwrite_newer_revision(tmp_path: Path) -> None:
    """An older failed update can never be (re)sent after a newer one was delivered."""
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _FakeSink()
        reg.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)

        # v1 failed earlier and sits in the dead-letter queue
        did_v1, status = await state.enqueue_delivery_retry_with_status(
            route_id="r1",
            destination_id="d1",
            message_dict=OutboundMessage(
                title="v1", description="stale", post_mode="update_or_create",
                update_key="board-1",
            ).model_dump(mode="json"),
            error="boom",
            max_attempts=1,
            update_key="board-1",
        )
        assert status == "dead_letter"

        # Newer v2 is delivered -> the older queued v1 is dismissed
        msg_v2 = OutboundMessage(
            title="v2", description="newer", post_mode="update_or_create", update_key="board-1"
        )
        r2 = await pipeline.deliver_single("d1", msg_v2)
        assert r2.success is True
        v1 = await state.get_delivery_outbox_item(did_v1)
        assert v1 is not None and v1["status"] == "dismissed"

        # A late manual retry of v1 cannot reach the sink
        item, prev = await state.claim_delivery_for_retry(did_v1)
        assert prev is None
        assert [c.title for c in sink.calls] == ["v2"]
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_late_failure_cannot_requeue_superseded_revision(tmp_path: Path) -> None:
    """A late failure of an older in-flight update is dropped when a newer one is queued."""
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        msg = OutboundMessage(title="old", post_mode="update_or_create", update_key="board-1")
        [(did_old, _)] = await state.enqueue_outbound(
            [{"destination_id": "d1", "message": msg.model_dump(mode="json")}]
        )
        [claimed] = await state.claim_due_deliveries(delivery_ids=[did_old])

        newer = OutboundMessage(title="new", post_mode="update_or_create", update_key="board-1")
        [(did_new, st)] = await state.enqueue_outbound(
            [{"destination_id": "d1", "message": newer.model_dump(mode="json")}]
        )
        assert st == "pending" and did_new != did_old

        # The older in-flight send now fails late: it must not return to the queue
        ok = await state.mark_delivery_retry_failed(
            did_old,
            error="late timeout",
            attempts=1,
            next_retry_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            dead_letter=False,
            lease_owner=claimed["lease_owner"],
            lease_generation=claimed["lease_generation"],
        )
        assert ok is True
        old = await state.get_delivery_outbox_item(did_old)
        assert old is not None and old["status"] == "dismissed"
        pending = await state.list_delivery_outbox(statuses=["pending"])
        assert [p["delivery_id"] for p in pending] == [did_new]
    finally:
        await state.close()


# ---------------------------------------------------------------------------

# EDB-R06: Active manual/retry delivery protected from stale reclaim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_manual_delivery_cannot_be_reclaimed(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "bridge.db"),
            delivery_retry_enabled=True,
            delivery_retry_interval_seconds=600,
        ),
        destinations={"d1": DestinationEntryConfig(plugin="fake.sink")},
        routes={"r1": RouteEntryConfig(formatter="fake", destinations=["d1"])},
    )
    bridge = BridgeApp(cfg)
    started = asyncio.Event()
    gate = asyncio.Event()
    sink = _FakeSink(started=started, gate=gate)
    await bridge.startup()
    bridge.registry.register_formatter("fake", _FakeFormatter())
    bridge.registry.register_sink("fake.sink", sink)
    try:
        did = await bridge.state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict=OutboundMessage(title="Manual", description="Slow").model_dump(
                mode="json"
            ),
            error="initial failure",
            next_retry_at=(datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
        )
        assert did is not None

        manual_task = asyncio.create_task(bridge.retry_delivery_now(did))
        await started.wait()
        assert did in bridge._active_deliveries

        # Simulate stale timestamps on disk while manual delivery is still genuinely running
        stale_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        async with bridge.state._transaction() as conn:
            await conn.execute(
                "UPDATE delivery_outbox SET updated_at = ?, lease_until = ? WHERE delivery_id = ?",
                (stale_ts, stale_ts, did),
            )

        # Retry worker pass must NOT reclaim or double-send the active delivery
        processed = await bridge.process_delivery_retries()
        assert processed["processed"] == 0

        gate.set()
        res = await manual_task
        assert res["ok"] is True
        assert res["item"]["status"] == "delivered"
        assert len(sink.calls) == 1
        row = await bridge.state.get_delivery_outbox_item(did)
        assert row is not None
        assert row["status"] == "delivered"
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# EDB-R07: Cancellation-safe transactions & failed COMMIT recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_during_begin_leaves_writer_usable(tmp_path: Path) -> None:
    db_path = tmp_path / "cancel_begin.db"
    state = StateStore(db_path)
    await state.initialize()
    ext_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        # Hold an external SQLite write lock so BEGIN IMMEDIATE blocks inside the worker thread
        ext_conn.execute("BEGIN IMMEDIATE")

        async def _writer() -> None:
            await state.set_state("test", "during_lock", "v1")

        task = asyncio.create_task(_writer())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        ext_conn.execute("ROLLBACK")
        ext_conn.close()

        # Subsequent writes MUST succeed without 'cannot start a transaction within a transaction'
        assert state._conn is not None
        assert not state._conn.in_transaction
        await state.set_state("test", "after_begin_cancel", "ok")
        assert await state.get_state("test", "after_begin_cancel") == "ok"

        # Also verify cancellation right after BEGIN IMMEDIATE before COMMIT
        entered = asyncio.Event()

        async def _mid_tx() -> None:
            async with state._transaction() as conn:
                await conn.execute(
                    "INSERT OR REPLACE INTO plugin_state "
                    "(owner_id, key, value_json, updated_at) "
                    "VALUES ('test', 'rolled_back', '\"bad\"', ?)",
                    (datetime.now(UTC).isoformat(),),
                )
                entered.set()
                await asyncio.sleep(5)

        t2 = asyncio.create_task(_mid_tx())
        await entered.wait()
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        assert not state._conn.in_transaction
        assert await state.get_state("test", "rolled_back") is None
        await state.set_state("test", "after_mid_cancel", "healthy")
        assert await state.get_state("test", "after_mid_cancel") == "healthy"
    finally:
        with contextlib.suppress(Exception):
            ext_conn.close()
        await state.close()


@pytest.mark.asyncio
async def test_failed_commit_leaves_writer_usable(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "failed_commit.db")
    await state.initialize()
    try:
        assert state._conn is not None
        await state._conn.execute("PRAGMA foreign_keys = ON")
        await state._conn.execute("CREATE TABLE _fk_parent (id INTEGER PRIMARY KEY)")
        await state._conn.execute(
            "CREATE TABLE _fk_child ("
            "id INTEGER PRIMARY KEY, "
            "parent_id INTEGER NOT NULL REFERENCES _fk_parent(id) DEFERRABLE INITIALLY DEFERRED"
            ")"
        )
        await state._conn.commit()

        # Insert succeeds; deferred FK violation fires at COMMIT time
        with pytest.raises(sqlite3.IntegrityError):
            async with state._transaction() as conn:
                await conn.execute("INSERT INTO _fk_child (id, parent_id) VALUES (1, 9999)")

        # Connection must have rolled back cleanly and remain usable for subsequent writes
        assert not state._conn.in_transaction
        await state.set_state("test", "after_failed_commit", "ok")
        assert await state.get_state("test", "after_failed_commit") == "ok"
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-R11: Deep-copy event isolation across routes and enrichers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nested_enrichment_does_not_mutate_original_event(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        fmt1 = _FakeFormatter(mutating=True)
        fmt2 = _FakeFormatter(mutating=False)
        reg.register_formatter("fmt1", fmt1)
        reg.register_formatter("fmt2", fmt2)
        reg.register_provider("mut_enrich", _MutatingEnricher())
        sink = _FakeSink()
        reg.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        r1 = RouteEntryConfig(
            filters=RouteFilterConfig(event_types=["demo.*"]),
            enrichers=["mut_enrich"],
            formatter="fmt1",
            destinations=["d1"],
        )
        r2 = RouteEntryConfig(
            filters=RouteFilterConfig(event_types=["demo.*"]),
            formatter="fmt2",
            destinations=["d1"],
        )
        pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=False)
        orig = _make_event(
            data={"nested": {"count": 1}},
            context={"meta": {"tags": ["initial"]}},
        )

        await pipeline.execute("r1", r1, [orig], trigger_mode=TriggerMode.MANUAL)
        await pipeline.execute("r2", r2, [orig], trigger_mode=TriggerMode.MANUAL)

        assert orig.data["nested"]["count"] == 1
        assert orig.context["meta"]["tags"] == ["initial"]
        assert len(fmt2.seen_snapshots) == 1
        r2_data, r2_ctx = fmt2.seen_snapshots[0]
        assert r2_data["nested"]["count"] == 1
        assert r2_ctx["meta"]["tags"] == ["initial"]
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-R08: Reload preserves paused debounced routes & config env rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reload_preserves_paused_debounce_route(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "bridge.db")),
        destinations={"d1": DestinationEntryConfig(plugin="fake.sink")},
        routes={
            "r_deb": RouteEntryConfig(
                mode="event_driven",
                debounce_seconds=1.0,
                filters=RouteFilterConfig(event_types=["demo.*"]),
                formatter="fake",
                destinations=["d1"],
            )
        },
    )
    sink = _FakeSink()
    _FakeBridgePlugin.shared_sink = sink
    bridge = BridgeApp(cfg, plugins=[_FakeBridgePlugin()])
    await bridge.startup()
    try:
        assert bridge.scheduler.pause_route("r_deb") is True
        assert "r_deb" in bridge.scheduler.paused_routes

        # Reload with an updated config containing the same route
        new_cfg = cfg.model_copy(deep=True)
        await bridge.reload(new_cfg)

        assert "r_deb" in bridge.scheduler.paused_routes
        assert bridge._host_bus_session is not None
        signed_ev = bridge.session_keys.sign_event(
            bridge._host_bus_session, _make_event(event_id="ev-paused-1")
        )
        await bridge.bus.publish(signed_ev)
        await asyncio.sleep(1.2)
        assert len(sink.calls) == 0
    finally:
        await bridge.shutdown()


def test_config_rollback_restores_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    env_path = tmp_path / ".env"
    cfg_path.write_text(
        yaml.safe_dump({"app": {"name": "Initial"}}),
        encoding="utf-8",
    )
    env_path.write_text("EDB_TEST_EXIST=old_val\n", encoding="utf-8")

    monkeypatch.setenv("EDB_TEST_EXIST", "old_val")
    monkeypatch.delenv("EDB_TEST_ADDED", raising=False)

    cm = ConfigManager(cfg_path)
    snap = cm.snapshot()

    raw = cm.read_raw()
    raw.setdefault("app", {})["name"] = "Updated"
    cm.save_raw(
        raw,
        env_updates={"EDB_TEST_EXIST": "new_val", "EDB_TEST_ADDED": "added_val"},
    )
    assert os.environ["EDB_TEST_EXIST"] == "new_val"
    assert os.environ["EDB_TEST_ADDED"] == "added_val"

    cm.restore(snap)
    assert os.environ["EDB_TEST_EXIST"] == "old_val"
    assert "EDB_TEST_ADDED" not in os.environ
    assert cm.read_raw()["app"]["name"] == "Initial"
    assert "old_val" in env_path.read_text(encoding="utf-8")
    assert "EDB_TEST_ADDED" not in env_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# EDB-R12: Shutdown deadline closes admission and accounts for accepted work
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_deadline_accounts_for_accepted_work() -> None:
    bus = EventBus()
    started = asyncio.Event()
    block = asyncio.Event()
    completed: list[str] = []

    async def _slow_sub(ev: InternalEvent) -> None:
        started.set()
        await block.wait()
        completed.append(ev.event_id)

    bus.subscribe("demo.*", _slow_sub, owner_id="test")
    await bus.start()

    ids = [f"ev-{i}" for i in range(4)]
    for eid in ids:
        await bus.publish(_make_event(event_id=eid))

    await started.wait()
    undelivered = await bus.stop(drain_timeout=0.05)

    # Admission must be closed after stop()
    with pytest.raises(RuntimeError, match="stopped"):
        await bus.publish(_make_event(event_id="ev-after-stop"))

    undelivered_ids = [e.event_id for e in undelivered]
    assert set(completed) | set(undelivered_ids) == set(ids)
    assert len(completed) + len(undelivered_ids) == 4
    assert [e.event_id for e in bus.undelivered_events] == undelivered_ids


# ---------------------------------------------------------------------------
# EDB-R09: Transactional pack install & active version verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_pack_activation_restores_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packs_dir = tmp_path / "packs"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "bridge.db"),
            packs_dir=str(packs_dir),
            allow_unsigned_packs=True,
        )
    )
    bridge = BridgeApp(cfg)
    await bridge.startup()
    try:
        v1_bytes = _make_test_ebpack(tmp_path, "demo_pack", "1.0.0")
        v2_bytes = _make_test_ebpack(tmp_path, "demo_pack", "2.0.0")

        res1 = await bridge.install_ebpack(v1_bytes, overwrite=True)
        assert res1["ok"] is True
        loaded1 = bridge.packs.get("demo_pack")
        assert loaded1 is not None
        assert loaded1.manifest.pack.version == "1.0.0"

        orig_reload = bridge._reload_unlocked
        fail_once = {"flag": True}

        async def _flaky_reload(
            new_cfg: BridgeConfig, *, already_stopped: bool = False
        ) -> None:
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("simulated activation failure")
            await orig_reload(new_cfg, already_stopped=already_stopped)

        monkeypatch.setattr(bridge, "_reload_unlocked", _flaky_reload)

        with pytest.raises(RuntimeError, match="simulated activation failure"):
            await bridge.install_ebpack(v2_bytes, overwrite=True)

        # Previous generation v1.0.0 must be restored on disk AND in runtime registry
        assert (packs_dir / "demo_pack.ebpack").read_bytes() == v1_bytes
        active = bridge.packs.get("demo_pack")
        assert active is not None
        assert active.manifest.pack.version == "1.0.0"
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_pack_install_requires_active_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packs_dir = tmp_path / "packs"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "bridge.db"),
            packs_dir=str(packs_dir),
            allow_unsigned_packs=True,
        )
    )
    bridge = BridgeApp(cfg)
    await bridge.startup()
    try:
        v1_bytes = _make_test_ebpack(tmp_path, "demo_pack", "1.0.0")
        v2_bytes = _make_test_ebpack(tmp_path, "demo_pack", "2.0.0")
        await bridge.install_ebpack(v1_bytes, overwrite=True)

        # Simulate reload leaving v1.0.0 active (e.g. shadowed by higher-priority pack source)
        orig_reload = bridge._reload_unlocked
        noop_once = {"flag": True}

        async def _shadowed_reload(
            new_cfg: BridgeConfig, *, already_stopped: bool = False
        ) -> None:
            if noop_once["flag"]:
                noop_once["flag"] = False
                return  # leaves v1.0.0 loaded instead of activating v2.0.0
            await orig_reload(new_cfg, already_stopped=already_stopped)

        monkeypatch.setattr(bridge, "_reload_unlocked", _shadowed_reload)

        with pytest.raises(RuntimeError, match="expected version '2.0.0'"):
            await bridge.install_ebpack(v2_bytes, overwrite=True)

        assert (packs_dir / "demo_pack.ebpack").read_bytes() == v1_bytes
        active = bridge.packs.get("demo_pack")
        assert active is not None
        assert active.manifest.pack.version == "1.0.0"
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# EDB-R10: Discord Gateway close codes 4007 & 4009 reset session and re-IDENTIFY
# ---------------------------------------------------------------------------


async def _run_gateway_close_code_check(close_code: int) -> list[int]:
    received_ops: list[int] = []
    conn_count = 0

    async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
        nonlocal conn_count
        conn_count += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": OP_HELLO, "d": {"heartbeat_interval": 60000}})
        msg = await ws.receive_json()
        received_ops.append(int(msg["op"]))
        if conn_count == 1:
            await ws.send_json(
                {
                    "op": OP_DISPATCH,
                    "s": 7,
                    "t": "READY",
                    "d": {"session_id": "sess-old", "resume_gateway_url": "wss://resume.invalid"},
                }
            )
            await asyncio.sleep(0.02)
            await ws.close(code=close_code, message=b"reset")
        else:
            await ws.close(code=1000, message=b"done")
        return ws

    app = web.Application()
    app.router.add_get("/gateway", _ws_handler)
    server = TestServer(app)
    await server.start_server()
    try:
        ws_url = str(server.make_url("/gateway")).replace("http://", "ws://")
        cfg = DiscordAppInterfaceConfig(
            enabled=True,
            bot_token="bot-tok",
            application_id="app-1",
            mode="gateway",
        )
        bridge = BridgeApp(BridgeConfig())
        handler = DiscordInteractionHandler(bridge, cfg)
        async with aiohttp.ClientSession() as session:
            client = DiscordGatewayClient(
                cfg,
                handler,
                session,
                gateway_url_override=ws_url,
                network_policy=OutboundNetworkPolicy(allow_private_networks=True),
            )
            await client.run_single_session(ws_url)
            assert client._session_id is None
            assert client._resume_gateway_url is None
            assert client._seq is None
            await client.run_single_session(ws_url)
        return received_ops
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_gateway_invalid_sequence_reidentifies() -> None:
    ops = await _run_gateway_close_code_check(4007)
    assert ops == [OP_IDENTIFY, OP_IDENTIFY]


@pytest.mark.asyncio
async def test_gateway_session_timeout_reidentifies() -> None:
    ops = await _run_gateway_close_code_check(4009)
    assert ops == [OP_IDENTIFY, OP_IDENTIFY]


# ---------------------------------------------------------------------------
# EDB-R13: Cancelled AI proposal transitions to explicit 'uncertain' state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_ai_proposal_has_recoverable_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "bridge.db")),
        ai=AiConfig(
            enabled=True,
            mode="orchestrator_confirm",
            allowed_actions=["trigger_route"],
        ),
        routes={"r1": RouteEntryConfig(formatter="fake", destinations=[])},
    )
    bridge = BridgeApp(cfg)
    await bridge.startup()
    try:
        orch = bridge.ai
        tool = orch._tools["trigger_route"]
        prop = orch._create_proposal(tool, {"route_id": "r1", "dry_run": True}, username="admin")

        started = asyncio.Event()
        block = asyncio.Event()

        async def _slow_exec(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            started.set()
            await block.wait()
            return {"ok": True}

        monkeypatch.setattr(orch, "_execute_tool", _slow_exec)

        task = asyncio.create_task(
            orch.approve_proposal(
                prop.proposal_id,
                approver_role=Role.ADMIN,
                approver_name="admin",
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        updated = orch.get_proposal(prop.proposal_id)
        assert updated is not None
        assert updated.status == "uncertain"
        assert updated.error is not None and "cancelled" in updated.error.lower()
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# Supplementary Wave 5 checks: EDB-R01, EDB-R10, EDB-R17, EDB-R18
# ---------------------------------------------------------------------------


def test_http_deployment_security_fail_closed() -> None:
    # Loopback local mode is allowed
    validate_http_deployment_security(host="127.0.0.1", auth_mode="local")
    # Non-loopback unauthenticated local mode must fail closed
    with pytest.raises(RuntimeError, match="unauthenticated 'local'"):
        validate_http_deployment_security(host="0.0.0.0", auth_mode="local")
    # Non-loopback local mode WITH api_token is allowed
    validate_http_deployment_security(host="0.0.0.0", auth_mode="local", api_token="tok-123")
    # Non-loopback uninitialized remote mode without bootstrap token must fail closed
    with pytest.raises(RuntimeError, match="without bootstrap credentials"):
        validate_http_deployment_security(
            host="0.0.0.0", auth_mode="remote", has_admin=False, setup_token_configured=False
        )
    # Non-loopback uninitialized remote mode WITH setup token is allowed
    validate_http_deployment_security(
        host="0.0.0.0", auth_mode="remote", has_admin=False, setup_token_configured=True
    )
    # Non-loopback initialized remote mode (admin exists) is allowed
    validate_http_deployment_security(host="0.0.0.0", auth_mode="remote", has_admin=True)


@pytest.mark.asyncio
async def test_discord_app_interface_uses_policy_enforcing_resolver() -> None:
    cfg = BridgeConfig(
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(auth_mode="remote"),
            discord_app=DiscordAppInterfaceConfig(
                enabled=True,
                bot_token="tok",
                application_id="app1",
                mode="http",
            ),
        )
    )
    bridge = BridgeApp(cfg)
    iface = DiscordAppInterface(cfg.interfaces.discord_app)
    guard = PermissionGuard("discord_app", [])
    await iface.start(
        InterfaceContext(
            interface_id="discord_app",
            guard=guard,
            app=bridge,
            timers=ScopedTimers(guard, bridge.timers),
            logger=logging.getLogger("test.discord_app"),
        )
    )
    try:
        assert iface._session is not None
        connector = iface._session.connector
        assert isinstance(connector, aiohttp.TCPConnector)
        assert isinstance(connector._resolver, PolicyEnforcingResolver)
    finally:
        await iface.stop()


@pytest.mark.asyncio
async def test_long_retry_after_hands_off_to_durable_outbox(tmp_path: Path) -> None:
    async def _rate_limited(_request: web.Request) -> web.Response:
        return web.json_response({"retry_after": 120.0}, status=429)

    app = web.Application()
    app.router.add_post("/api/webhooks/1/tok", _rate_limited)
    server = TestServer(app)
    await server.start_server()

    state = StateStore(tmp_path / "state.db")
    await state.initialize()
    try:
        async with aiohttp.ClientSession() as session:
            ctx = _make_plugin_ctx(state, "discord")
            sink = DiscordWebhookSink(ctx, session)
            reg = PluginRegistry()
            reg.register_sink("discord.webhook", sink)
            dests = {
                "wh1": DestinationEntryConfig(
                    plugin="discord.webhook",
                    settings={"webhook_url": str(server.make_url("/api/webhooks/1/tok"))},
                )
            }
            pipeline = Pipeline(reg, TargetRegistry(), dests, state, retry_enabled=True)
            before = datetime.now(UTC)
            rec = await pipeline.deliver_single(
                "wh1", OutboundMessage(title="RL", description="Test"), route_id="r1"
            )
            assert rec.success is False
            assert rec.disposition == "retry_queued"
            assert rec.retry_after_seconds == pytest.approx(120.0)
            rows = await state.list_delivery_outbox(statuses=["pending"])
            assert len(rows) == 1
            scheduled_at = datetime.fromisoformat(rows[0]["next_retry_at"])
            assert (scheduled_at - before).total_seconds() >= 110.0
    finally:
        await state.close()
        await server.close()


def test_overlength_action_custom_id_omitted_not_truncated() -> None:
    msg = OutboundMessage(
        title="Buttons",
        actions=[
            MessageAction(label="Valid", action="trigger_route", ref="short_route"),
            MessageAction(label="TooLong", action="trigger_route", ref="x" * 120),
        ],
    )
    payload = build_app_message_payload(msg)
    components = payload.get("components", [])
    assert len(components) == 1
    buttons = components[0]["components"]
    assert len(buttons) == 1
    assert buttons[0]["label"] == "Valid"
    assert buttons[0]["custom_id"] == "edb:trigger:short_route"
