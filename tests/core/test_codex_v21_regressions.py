"""Executable regression tests for Codex Astra pre-v2.1.0 findings (EDB-001 through EDB-023)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import ValidationError

from edbridge.core.app import BridgeApp
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    DestinationEntryConfig,
    DiscordAppInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
    RouteFilterConfig,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.interfaces import EventSink, MessageFormatter
from edbridge.core.pipeline import Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.state import StateStore
from edbridge.core.targets import TargetRegistry
from edbridge.core.timers import TimerService
from edbridge.interfaces.http.server import create_web_app
from edbridge.sdk import SimplePlugin


class _FakeFormatter(MessageFormatter):
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.seen_campaigns: list[str | None] = []

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        if self.fail:
            raise RuntimeError("formatter crashed")
        camp = event.context.get("campaign")
        self.seen_campaigns.append(camp["campaign_id"] if isinstance(camp, dict) else None)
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
        if self.fail:
            raise RuntimeError("formatter batch crashed")
        return [
            OutboundMessage(
                title=f"Digest ({len(events)})",
                description=",".join(e.event_id for e in events),
            )
        ]


class _FakeSink(EventSink):
    def __init__(
        self,
        *,
        fail_next: int = 0,
        delay_seconds: float = 0.0,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self.calls: list[OutboundMessage] = []
        self.fail_next = fail_next
        self.delay_seconds = delay_seconds
        self.gate = gate
        self.started = started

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
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=f"ext-{len(self.calls)}",
        )


def _make_event(
    event_type: str = "demo.alert",
    *,
    event_id: str | None = None,
    data: dict[str, Any] | None = None,
) -> InternalEvent:
    kwargs: dict[str, Any] = {
        "event_type": event_type,
        "source_id": "test",
        "data": data or {},
    }
    if event_id is not None:
        kwargs["event_id"] = event_id
    return InternalEvent(**kwargs)


# ---------------------------------------------------------------------------
# EDB-001: Opening a second StateStore must never invalidate live claims
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb001_second_state_store_preserves_live_processing_claims(tmp_path: Path) -> None:
    db_file = tmp_path / "shared.db"
    store1 = StateStore(db_file)
    store2 = StateStore(db_file)
    await store1.initialize()
    try:
        due_at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        did = await store1.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "Hello"},
            error="boom",
            max_attempts=4,
            next_retry_at=due_at,
        )
        claimed1 = await store1.claim_due_deliveries(limit=10)
        assert [c["delivery_id"] for c in claimed1] == [did]

        # A secondary CLI process opens the same database
        await store2.initialize()

        # Original claim must remain exclusively in 'processing' and NOT be reclaimable
        item = await store2.get_delivery_outbox_item(did)
        assert item is not None
        assert item["status"] == "processing"
        claimed2 = await store2.claim_due_deliveries(limit=10)
        assert claimed2 == []
    finally:
        await store2.close()
        await store1.close()


# ---------------------------------------------------------------------------
# EDB-002: Concurrent idempotency reservation prevents duplicate sends
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb002_concurrent_idempotency_barrier_sends_exactly_once() -> None:
    """Wave 7: a keyed message is recorded once in the outbox, so concurrent callers can
    never cause a second external send. Only the claiming caller reports acceptance; the
    others observe the single in-flight row instead of a false success."""
    state = StateStore(":memory:")
    await state.initialize()
    try:
        registry = PluginRegistry()
        sink = _FakeSink(delay_seconds=0.02)
        registry.register_sink("fake.sink", sink)
        registry.register_formatter("fmt", _FakeFormatter())
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(registry, TargetRegistry(), dests, state, retry_enabled=False)

        msg = OutboundMessage(title="Alert", idempotency_key="unique-op-42")
        barrier = asyncio.Barrier(20)

        async def _worker() -> DeliveryReceipt:
            await barrier.wait()
            return await pipeline.deliver_single("d1", msg)

        receipts = await asyncio.gather(*(_worker() for _ in range(20)))
        assert len(sink.calls) == 1
        assert sum(1 for r in receipts if r.success) >= 1
        assert len({r.delivery_id for r in receipts}) == 1
        rows = await state.list_delivery_outbox()
        assert [r["status"] for r in rows] == ["delivered"]

        # Once accepted, repeating the keyed message is a no-op success.
        again = await pipeline.deliver_single("d1", msg)
        assert again.success is True
        assert len(sink.calls) == 1

        # A definite failure leaves ONE durable row; the operator retry sends it again.
        failing_sink = _FakeSink(fail_next=1)
        registry.register_sink("flaky.sink", failing_sink)
        dests2 = {"d2": DestinationEntryConfig(plugin="flaky.sink")}
        pipeline2 = Pipeline(registry, TargetRegistry(), dests2, state, retry_enabled=False)
        msg2 = OutboundMessage(title="Retryable", idempotency_key="retry-key-1")
        r_fail = await pipeline2.deliver_single("d2", msg2)
        assert r_fail.success is False
        assert r_fail.disposition == "dead_lettered"
        item, prev = await state.claim_delivery_for_retry(str(r_fail.delivery_id))
        assert item is not None and prev == "dead_letter"
        r_ok = await pipeline2.send_claimed(item)
        assert r_ok.success is True
        assert len(failing_sink.calls) == 2
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-003: Accepted external send is never turned into a failure or retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb003_successful_send_preserved_when_post_bookkeeping_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = StateStore(":memory:")
    await state.initialize()
    try:
        registry = PluginRegistry()
        sink = _FakeSink()
        registry.register_sink("fake.sink", sink)
        registry.register_formatter("fmt", _FakeFormatter())
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(registry, TargetRegistry(), dests, state, retry_enabled=True)

        async def _broken_mark(*_args: Any, **_kwargs: Any) -> bool:
            raise RuntimeError("sqlite disk I/O error during post-send bookkeeping")

        monkeypatch.setattr(state, "mark_delivery_delivered", _broken_mark)

        route = RouteEntryConfig(
            mode="manual",
            formatter="fmt",
            destinations=["d1"],
        )
        ev = _make_event(data={"body": "important", "idem": "idem-accepted-1"})
        res = await pipeline.execute("r1", route, [ev], trigger_mode=TriggerMode.MANUAL)
        assert res.status == "ok"
        assert len(res.receipts) == 1
        assert res.receipts[0].success is True
        assert len(sink.calls) == 1

        # Zero retries queued for an already-accepted send (the row stays leased, and
        # stale-lease recovery reconciles it without a blind resend).
        assert await state.list_delivery_outbox(statuses=["pending", "dead_letter"]) == []
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-004: Older delivery completion must not dismiss a newer queued update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb004_older_update_completion_does_not_dismiss_newer_queued_update() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    try:
        registry = PluginRegistry()
        started = asyncio.Event()
        gate = asyncio.Event()
        sink = _FakeSink(gate=gate, started=started)
        registry.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        pipeline = Pipeline(registry, TargetRegistry(), dests, state, retry_enabled=True)

        # Report A starts delivering and blocks inside the sink
        msg_a = OutboundMessage(
            title="Report A (older)",
            post_mode="update_or_create",
            update_key="status-card",
        )
        task_a = asyncio.create_task(pipeline.deliver_single("d1", msg_a))
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # While A is in-flight, newer Report B is queued for the same card
        due_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
        did_b = await state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={
                "title": "Report B (newer)",
                "post_mode": "update_or_create",
                "update_key": "status-card",
            },
            error="transient 503",
            max_attempts=4,
            next_retry_at=due_at,
            update_key="status-card",
        )

        # Now let older Report A complete
        gate.set()
        receipt_a = await task_a
        assert receipt_a.success is True

        # Newer Report B must STILL be pending (NOT dismissed by older Report A)
        item_b = await state.get_delivery_outbox_item(did_b)
        assert item_b is not None
        assert item_b["status"] == "pending"

        # An even newer Report C coalesces into the single pending row: newest content wins
        msg_c = OutboundMessage(
            title="Report C (newest)",
            post_mode="update_or_create",
            update_key="status-card",
        )
        await pipeline.deliver_single("d1", msg_c)
        pending = await state.list_delivery_outbox(statuses=["pending"])
        assert [p["delivery_id"] for p in pending] == [did_b]
        assert pending[0]["message"]["title"] == "Report C (newest)"

        # When the row is sent, the destination receives C (never B after C).
        sent = await state.claim_due_deliveries(
            now_iso=(datetime.now(UTC) + timedelta(seconds=120)).isoformat(),
            delivery_ids=[did_b],
        )
        assert len(sent) == 1
        await pipeline.send_claimed(sent[0])
        assert [c.title for c in sink.calls] == ["Report A (older)", "Report C (newest)"]
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-005: Failed compound write rolls back cleanly before unrelated writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb005_failed_compound_transaction_rolls_back_before_unrelated_write(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "tx.db"
    store = StateStore(db_file)
    await store.initialize()
    try:
        due_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
        orig_id = await store.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "Original Pending"},
            error="err1",
            max_attempts=4,
            next_retry_at=due_at,
            update_key="board",
            delivery_id="dup-id-1",
        )
        await store.buffer_event("r1", '{"x": 1}')
        [(row_id, _)] = await store.peek_buffered_events_with_ids("r1")

        # One compound write: a valid new intent, then a PRIMARY KEY collision, plus the
        # buffer consumption. The collision must roll back ALL of it.
        with pytest.raises(sqlite3.IntegrityError):
            await store.enqueue_outbound(
                [
                    {
                        "destination_id": "d1",
                        "message": {"title": "Should roll back"},
                        "delivery_id": "new-id-2",
                    },
                    {
                        "destination_id": "d1",
                        "message": {"title": "Colliding"},
                        "delivery_id": "dup-id-1",
                    },
                ],
                consume_buffer=("r1", [row_id]),
            )

        # Perform an unrelated write; it must NOT commit any part of the failed transaction
        await store.set_state("owner.test", "k", {"ok": True})
    finally:
        await store.close()

    # Reopen and assert the original state was completely preserved
    store_reopen = StateStore(db_file)
    await store_reopen.initialize()
    try:
        orig = await store_reopen.get_delivery_outbox_item(orig_id)
        assert orig is not None
        assert orig["status"] == "pending"
        assert orig["message"]["title"] == "Original Pending"
        assert await store_reopen.get_delivery_outbox_item("new-id-2") is None
        assert await store_reopen.count_buffered_events("r1") == 1
        assert await store_reopen.get_state("owner.test", "k") == {"ok": True}
    finally:
        await store_reopen.close()


# ---------------------------------------------------------------------------
# EDB-006: Corrupt record in claimed batch quarantined without stranding others
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb006_corrupt_outbox_record_quarantined_without_stranding_healthy_rows() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    try:
        past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
        id_1 = await state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "Healthy 1"},
            error="e1",
            next_retry_at=past,
        )
        id_bad = await state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "Will Corrupt"},
            error="e2",
            next_retry_at=past,
        )
        id_2 = await state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict={"title": "Healthy 2"},
            error="e3",
            next_retry_at=past,
        )

        # Corrupt middle row JSON directly in SQLite
        conn = state._require_conn()
        await conn.execute(
            "UPDATE delivery_outbox SET message_json = '{not valid json' WHERE delivery_id = ?",
            (id_bad,),
        )

        claimed = await state.claim_due_deliveries(limit=10)
        assert {c["delivery_id"] for c in claimed} == {id_1, id_2}

        bad_row = await state.get_delivery_outbox_item(id_bad)
        assert bad_row is not None
        assert bad_row["status"] == "dead_letter"
        assert "Corrupt outbox record" in (bad_row["last_error"] or "")

        # Listing outbox also remains safe
        listed = await state.list_delivery_outbox(limit=10)
        assert len(listed) == 3
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-007 & EDB-008: Overlapping globs fire once & campaigns stay isolated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb007_and_008_overlapping_globs_fire_once_and_campaigns_do_not_bleed() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    bus = EventBus()
    timers = TimerService()
    await bus.start()
    try:
        registry = PluginRegistry()
        fmt = _FakeFormatter()
        sink = _FakeSink()
        registry.register_formatter("fmt", fmt)
        registry.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        campaigns = {
            "camp_a": CampaignConfig(name="Alpha", routes=["route_a"]),
            "camp_b": CampaignConfig(name="Beta", routes=["route_b"]),
        }
        routes = {
            "route_a": RouteEntryConfig(
                mode="event_driven",
                filters=RouteFilterConfig(event_types=["demo.*", "demo.alert"]),
                formatter="fmt",
                destinations=["d1"],
                campaign_id="camp_a",
            ),
            "route_b": RouteEntryConfig(
                mode="event_driven",
                filters=RouteFilterConfig(event_types=["demo.alert"]),
                formatter="fmt",
                destinations=["d1"],
                campaign_id="camp_b",
            ),
        }
        pipeline = Pipeline(
            registry, TargetRegistry(), dests, state, campaigns=campaigns, retry_enabled=False
        )
        scheduler = RouteScheduler(
            routes, bus, timers, pipeline, registry, TargetRegistry(), state
        )
        await scheduler.start()

        ev = _make_event("demo.alert", data={"body": "shared"})
        await bus.publish(ev)
        await bus.drain()

        # route_a had 2 overlapping patterns (demo.* and demo.alert) -> 1 send
        # route_b had 1 pattern -> 1 send (total 2 sends, NOT 3)
        assert len(sink.calls) == 2
        assert sorted(c or "" for c in fmt.seen_campaigns) == ["camp_a", "camp_b"]
        assert "campaign" not in ev.context
        await scheduler.stop()
    finally:
        await timers.stop_all()
        await bus.stop()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-009: Non-destructive buffer flush retains input on formatter failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb009_digest_retains_buffered_events_when_formatter_unavailable_or_fails() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    bus = EventBus()
    timers = TimerService()
    await bus.start()
    try:
        registry = PluginRegistry()
        sink = _FakeSink()
        registry.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        routes = {
            "digest_r": RouteEntryConfig(
                mode="timed",
                action="digest",
                interval_seconds=60.0,
                formatter="missing_fmt",
                destinations=["d1"],
            )
        }
        pipeline = Pipeline(registry, TargetRegistry(), dests, state, retry_enabled=True)
        scheduler = RouteScheduler(
            routes, bus, timers, pipeline, registry, TargetRegistry(), state
        )
        await scheduler.start()

        ev1 = _make_event("demo.alert", event_id="e1")
        ev2 = _make_event("demo.alert", event_id="e2")
        fp = scheduler._binding_fingerprint("digest_r", routes["digest_r"])
        await state.buffer_event("digest_r", ev1.model_dump_json(), binding_fingerprint=fp)
        await state.buffer_event("digest_r", ev2.model_dump_json(), binding_fingerprint=fp)

        # Trigger while formatter is missing -> error, but both buffered events MUST remain
        res_err = await scheduler.trigger_route("digest_r")
        assert res_err.status == "error"
        assert await state.count_buffered_events("digest_r") == 2

        # Register a crashing formatter -> error, buffered events STILL retained
        registry.register_formatter("missing_fmt", _FakeFormatter(fail=True))
        res_crash = await scheduler.trigger_route("digest_r")
        assert res_crash.status == "error"
        assert await state.count_buffered_events("digest_r") == 2

        # Dry-run with healthy formatter -> buffered events STILL retained
        registry.register_formatter("missing_fmt", _FakeFormatter(fail=False))
        res_dry = await scheduler.trigger_route("digest_r", dry_run=True)
        assert res_dry.status == "dry_run"
        assert await state.count_buffered_events("digest_r") == 2

        # Real flush succeeds -> delivered and buffer cleared
        res_ok = await scheduler.trigger_route("digest_r")
        assert res_ok.status == "ok"
        assert len(sink.calls) == 1
        assert await state.count_buffered_events("digest_r") == 0
        await scheduler.stop()
    finally:
        await timers.stop_all()
        await bus.stop()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-010: Debounce respects pause & rebuild recovers buffered debounce timers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb010_debounce_respects_pause_and_recovers_timers_after_scheduler_rebuild() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    bus = EventBus()
    timers = TimerService()
    await bus.start()
    try:
        registry = PluginRegistry()
        sink = _FakeSink()
        registry.register_formatter("fmt", _FakeFormatter())
        registry.register_sink("fake.sink", sink)
        dests = {"d1": DestinationEntryConfig(plugin="fake.sink")}
        routes = {
            "deb_r": RouteEntryConfig(
                mode="event_driven",
                debounce_seconds=0.05,
                filters=RouteFilterConfig(event_types=["demo.*"]),
                formatter="fmt",
                destinations=["d1"],
            )
        }
        pipeline = Pipeline(registry, TargetRegistry(), dests, state, retry_enabled=False)

        # 1. Pause debounced route BEFORE timer fires -> 0 sends while paused
        sched1 = RouteScheduler(routes, bus, timers, pipeline, registry, TargetRegistry(), state)
        await sched1.start()
        await bus.publish(_make_event("demo.alert", event_id="deb-1"))
        await bus.drain()
        assert await state.count_buffered_events("deb_r") == 1
        assert sched1.pause_route("deb_r") is True
        await asyncio.sleep(0.12)
        assert len(sink.calls) == 0
        assert await state.count_buffered_events("deb_r") == 1
        await sched1.stop()

        # 2. Rebuild scheduler with the buffered event still in SQLite -> timer recovered & fires
        sched2 = RouteScheduler(routes, bus, timers, pipeline, registry, TargetRegistry(), state)
        await sched2.start()
        assert "deb_r" in sched2._debounce_timers
        await asyncio.sleep(0.12)
        assert len(sink.calls) == 1
        assert await state.count_buffered_events("deb_r") == 0
        await sched2.stop()
    finally:
        await timers.stop_all()
        await bus.stop()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-011: Graceful shutdown drains accepted events even with a blocked subscriber
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb011_shutdown_drains_accepted_bus_events_with_blocked_subscriber() -> None:
    bus = EventBus(max_concurrency=1)
    await bus.start()
    handled: list[str] = []
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _handler(ev: InternalEvent) -> None:
        if ev.event_id == "ev-1":
            first_entered.set()
            await release_first.wait()
        handled.append(ev.event_id)

    bus.subscribe("demo.*", _handler, owner_id="test")

    for i in range(1, 5):
        await bus.publish(_make_event("demo.alert", event_id=f"ev-{i}"))

    await asyncio.wait_for(first_entered.wait(), timeout=2.0)

    async def _release_soon() -> None:
        await asyncio.sleep(0.05)
        release_first.set()

    releaser = asyncio.create_task(_release_soon())
    await bus.stop(drain_timeout=3.0)
    await releaser

    assert handled == ["ev-1", "ev-2", "ev-3", "ev-4"]


# ---------------------------------------------------------------------------
# EDB-012: Route schedule validation & config rollback on reload failure
# ---------------------------------------------------------------------------


def test_edb012_route_validation_rejects_invalid_interval_cron_and_timezone() -> None:
    with pytest.raises(ValidationError):
        RouteEntryConfig(mode="timed", interval_seconds=0, formatter="default")
    with pytest.raises(ValidationError):
        RouteEntryConfig(mode="timed", interval_seconds=-10, formatter="default")
    with pytest.raises(ValidationError):
        RouteEntryConfig(mode="timed", interval_seconds=float("nan"), formatter="default")
    with pytest.raises(ValidationError):
        RouteEntryConfig(mode="timed", cron="not a cron", formatter="default")
    with pytest.raises(ValidationError):
        RouteEntryConfig(
            mode="timed",
            cron="*/5 * * * *",
            timezone="Mars/Olympus_Mons",
            formatter="default",
        )
    # Valid schedule passes
    ok = RouteEntryConfig(
        mode="timed", cron="*/5 * * * *", timezone="UTC", formatter="default"
    )
    assert ok.cron == "*/5 * * * *"


@pytest.mark.asyncio
async def test_edb012_studio_save_rolls_back_config_yaml_when_reload_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        (
            "app:\n  name: original-name\n  database_path: ':memory:'\n"
            "interfaces:\n  http:\n    auth_mode: local\n"
        ),
        encoding="utf-8",
    )
    cfg = BridgeConfig(
        app=AppSettings(name="original-name", database_path=":memory:"),
        interfaces=InterfacesConfig(),
    )
    bridge = BridgeApp(cfg, config_path=cfg_path, discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(bridge, ui_enabled=False)

    async def _failing_reload(new_cfg: BridgeConfig) -> None:
        if new_cfg.app.name == "broken-reload":
            raise RuntimeError("simulated runtime reload error")

    monkeypatch.setattr(bridge, "reload", _failing_reload)

    try:
        async with TestClient(TestServer(web_app)) as client:
            resp = await client.put(
                "/api/v1/config",
                json={"config": {"app": {"name": "broken-reload", "database_path": ":memory:"}}},
            )
            assert resp.status == 400
            # Persisted config.yaml must be rolled back to original-name
            assert "original-name" in cfg_path.read_text(encoding="utf-8")
            assert "broken-reload" not in cfg_path.read_text(encoding="utf-8")
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# EDB-013: Reload after start_sources=False must not start sources or timers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb013_maintenance_reload_does_not_start_sources_or_timers() -> None:
    started_count = 0

    class _TrackingPlugin(SimplePlugin):
        plugin_id = "tracking_src"
        name = "Tracking Source"
        description = "Tracks start() calls"

        async def start(self) -> None:
            nonlocal started_count
            started_count += 1

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", delivery_retry_enabled=True),
        routes={
            "timed_r": RouteEntryConfig(
                mode="timed",
                interval_seconds=10.0,
                formatter="default",
            )
        },
    )
    bridge = BridgeApp(cfg, plugins=[_TrackingPlugin()], discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        assert started_count == 0
        assert bridge.timers.list_timers() == []

        await bridge.reload(cfg)
        assert started_count == 0
        assert bridge.timers.list_timers() == []
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# EDB-015: Release asset builder enforces --require-signed fail-closed gate
# ---------------------------------------------------------------------------


def test_edb015_release_assets_require_signed_fails_without_key(tmp_path: Path) -> None:
    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import build_release_assets

    with pytest.raises(ValueError, match="Release signing key is required"):
        build_release_assets.build_release_assets(
            out_dir=tmp_path / "out",
            signing_key_pem="",
            require_signed=True,
        )


# ---------------------------------------------------------------------------
# EDB-016 & EDB-023: Unknown destination fails & triggered_by preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edb016_and_023_unknown_destination_fails_and_triggered_by_preserved() -> None:
    state = StateStore(":memory:")
    await state.initialize()
    try:
        registry = PluginRegistry()
        registry.register_formatter("fmt", _FakeFormatter())
        pipeline = Pipeline(registry, TargetRegistry(), {}, state, retry_enabled=True)

        route_missing_dest = RouteEntryConfig(
            mode="manual",
            formatter="fmt",
            destinations=["does_not_exist"],
        )
        ev = _make_event("demo.alert")
        res = await pipeline.execute(
            "r_bad_dest",
            route_missing_dest,
            [ev],
            trigger_mode=TriggerMode.MANUAL,
            triggered_by="operator:alice",
        )
        assert res.status == "error"
        assert len(res.receipts) == 1
        assert res.receipts[0].success is False
        assert "Unknown destination 'does_not_exist'" in (res.receipts[0].error or "")
        assert res.triggered_by == "operator:alice"

        # Early-return paths (filtered-out, unknown formatter, dry-run) preserve triggered_by
        res_skip = await pipeline.execute(
            "r_bad_dest",
            route_missing_dest,
            [],
            trigger_mode=TriggerMode.MANUAL,
            triggered_by="operator:bob",
        )
        assert res_skip.status == "skipped"
        assert res_skip.triggered_by == "operator:bob"

        route_bad_fmt = RouteEntryConfig(
            mode="manual",
            formatter="nope",
            destinations=["does_not_exist"],
        )
        res_fmt = await pipeline.execute(
            "r_bad_fmt",
            route_bad_fmt,
            [ev],
            trigger_mode=TriggerMode.MANUAL,
            triggered_by="operator:carol",
        )
        assert res_fmt.status == "error"
        assert res_fmt.triggered_by == "operator:carol"

        history = await state.get_run_history(limit=10)
        by_who = {row["triggered_by"] for row in history}
        assert {"operator:alice", "operator:bob", "operator:carol"} <= by_who
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# Discord HTTP: shared replay cache across requests & deferred type 5 + PATCH
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discord_http_shared_replay_cache_and_deferred_followup_patch() -> None:
    priv = Ed25519PrivateKey.generate()
    pub_hex = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    followup_received = asyncio.Event()
    followup_bodies: list[dict[str, Any]] = []

    mock_discord = web.Application()

    async def handle_patch_original(request: web.Request) -> web.Response:
        followup_bodies.append(await request.json())
        followup_received.set()
        return web.json_response({"id": "msg-orig"})

    mock_discord.router.add_patch(
        "/api/v10/webhooks/{app_id}/{token}/messages/@original",
        handle_patch_original,
    )

    async with TestServer(mock_discord) as mock_srv:
        api_base = str(mock_srv.make_url("/api/v10"))
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=":memory:",
                network=OutboundNetworkPolicy(allow_private_networks=True),
            ),
            interfaces=InterfacesConfig(
                discord_app=DiscordAppInterfaceConfig(
                    enabled=True,
                    mode="http",
                    application_id="app-123",
                    public_key=pub_hex,
                    api_base_url=api_base,
                    admin_role_ids=["role-admin"],
                )
            ),
            routes={
                "ops_route": RouteEntryConfig(
                    mode="manual",
                    formatter="default",
                    destinations=[],
                )
            },
        )
        bridge = BridgeApp(cfg, discover_entrypoints=False)
        await bridge.startup(start_sources=False, start_interfaces=False)
        web_app = create_web_app(bridge, ui_enabled=False)

        async def _post_signed(client: TestClient, payload: dict[str, Any]) -> Any:
            raw = json.dumps(payload).encode("utf-8")
            ts = str(int(time.time()))
            sig = priv.sign(ts.encode("utf-8") + raw).hex()
            return await client.post(
                "/discord/interactions",
                data=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-Signature-Timestamp": ts,
                    "X-Signature-Ed25519": sig,
                },
            )

        try:
            async with TestClient(TestServer(web_app)) as client:
                # 1. Shared replay cache blocks replayed HTTP status interaction
                status_payload = {
                    "id": "http-inter-1",
                    "type": 2,
                    "member": {"roles": ["role-admin"], "user": {"id": "u1", "username": "alice"}},
                    "data": {"name": "edbridge", "options": [{"type": 1, "name": "status"}]},
                }
                r1 = await _post_signed(client, status_payload)
                assert r1.status == 200
                b1 = await r1.json()
                assert b1["type"] == 4
                assert "Status" in b1["data"]["embeds"][0]["title"]

                r2 = await _post_signed(client, status_payload)
                assert r2.status == 200
                b2 = await r2.json()
                assert "Duplicate or replayed" in b2["data"]["content"]

                # 2. Slow trigger command with application_id + token returns immediate type 5 ACK
                #    and asynchronously PATCHes @original
                trigger_payload = {
                    "id": "http-inter-2",
                    "application_id": "app-123",
                    "token": "tok-xyz",
                    "type": 2,
                    "member": {"roles": ["role-admin"], "user": {"id": "u1", "username": "alice"}},
                    "data": {
                        "name": "edbridge",
                        "options": [
                            {
                                "type": 1,
                                "name": "trigger",
                                "options": [
                                    {"name": "route_id", "value": "ops_route"},
                                    {"name": "dry_run", "value": True},
                                ],
                            }
                        ],
                    },
                }
                r_def = await _post_signed(client, trigger_payload)
                assert r_def.status == 200
                b_def = await r_def.json()
                assert b_def == {"type": 5, "data": {"flags": 64}}

                await asyncio.wait_for(followup_received.wait(), timeout=3.0)
                assert len(followup_bodies) == 1
                assert "Route Triggered: ops_route" in followup_bodies[0]["embeds"][0]["title"]

                # Replaying the deferred interaction ID is rejected synchronously
                r_dup = await _post_signed(client, trigger_payload)
                assert r_dup.status == 200
                b_dup = await r_dup.json()
                assert b_dup["type"] == 4
                assert "Duplicate or replayed" in b_dup["data"]["content"]
        finally:
            await bridge.shutdown()
