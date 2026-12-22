"""Fault-injection, migration, and lifecycle regression tests for Codex Astra Wave 6."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.bus import EventBus
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
    RouteFilterConfig,
)
from edbridge.core.events import (
    DeliveryReceipt,
    InternalEvent,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.interfaces import BridgePlugin, EventSink, MessageFormatter
from edbridge.core.packs import build_pack_archive
from edbridge.core.permissions import (
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.pipeline import DeliveryCoordinator, Pipeline
from edbridge.core.registry import PluginRegistry
from edbridge.core.scheduler import RouteScheduler
from edbridge.core.state import StateStore
from edbridge.core.targets import TargetRegistry
from edbridge.core.timers import TimerService
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.discord.app_sink import DiscordAppSink
from edbridge.plugins.discord.webhook import DiscordWebhookSink


class _SimpleFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [
            OutboundMessage(
                title=f"Event {event.event_type}",
                description=str(event.data.get("body") or event.event_id),
            )
        ]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [
            OutboundMessage(
                title=f"Batch ({len(events)})",
                description=",".join(str(e.data.get("body") or e.event_id) for e in events),
            )
        ]


class _RecorderSink(EventSink):
    def __init__(self, handler: Any | None = None) -> None:
        self.calls: list[tuple[str, OutboundMessage]] = []
        self._handler = handler

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        self.calls.append((destination_id, message))
        if self._handler is not None:
            res = self._handler(destination_id, message)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=f"ext-{len(self.calls)}",
            updated=message.post_mode == "update_or_create",
            disposition="accepted",
        )


class _SinkPlugin(BridgePlugin):
    plugin_id = "w6_sink"
    default_permissions = []

    def __init__(self, sink: EventSink | None = None) -> None:
        self._sink = sink or _RecorderSink()
        self._formatter = _SimpleFormatter()

    async def initialize(self, ctx: PluginContext) -> None:
        return None

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("w6_sink.dest", self._sink)
        registry.register_formatter("w6_fmt", self._formatter)


def _create_legacy_e045cec_db(db_path: Path, rows: list[dict[str, Any]]) -> None:
    """Create a genuine pre-Wave-5 (e045cec) SQLite DB without revision/lease columns."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE delivery_outbox (
                delivery_id TEXT PRIMARY KEY,
                route_id TEXT NOT NULL,
                destination_id TEXT NOT NULL,
                message_json TEXT NOT NULL,
                events_json TEXT NOT NULL DEFAULT '[]',
                update_key TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 1,
                max_attempts INTEGER NOT NULL DEFAULT 4,
                next_retry_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        for row in rows:
            conn.execute(
                """
                INSERT INTO delivery_outbox (
                    delivery_id, route_id, destination_id, message_json, events_json,
                    update_key, status, attempts, max_attempts, next_retry_at,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["delivery_id"],
                    row.get("route_id", "r1"),
                    row.get("destination_id", "d1"),
                    json.dumps(row["message"]),
                    json.dumps(row.get("events", [])),
                    row.get("update_key"),
                    row.get("status", "pending"),
                    row.get("attempts", 1),
                    row.get("max_attempts", 4),
                    row.get("next_retry_at"),
                    row.get("last_error", "network blip"),
                    row.get("created_at", "2026-01-01T00:00:00+00:00"),
                    row.get("updated_at", "2026-01-01T00:00:00+00:00"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _make_discord_ctx(state: StateStore) -> PluginContext:
    guard = PermissionGuard("discord", [Permission.STATE_READ, Permission.STATE_WRITE])
    return PluginContext(
        plugin_id="discord",
        guard=guard,
        bus=ScopedEventBus(guard, EventBus()),
        state=ScopedState(guard, state),
        timers=ScopedTimers(guard, TimerService()),
        settings={},
        logger=contextlib.nullcontext(),  # type: ignore[arg-type]
        network_policy=OutboundNetworkPolicy(mode="open"),
    )


def _make_pack_bytes(pack_id: str, version: str, tmp_dir: Path) -> bytes:
    pack_dir = tmp_dir / f"{pack_id}_{version.replace('.', '_')}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "pack": {
            "pack_id": pack_id,
            "name": f"Pack {pack_id}",
            "version": version,
            "description": f"Version {version}",
        },
    }
    (pack_dir / "bridge-pack.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    out_arc = tmp_dir / f"{pack_id}-{version}.ebpack"
    build_pack_archive(pack_dir, out_arc)
    return out_arc.read_bytes()


# ---------------------------------------------------------------------------
# EDB-W5-01: Legacy revision=0 migration & retry survival
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_revision_zero_pending_update_survives_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_pending.db"
    past_due = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    _create_legacy_e045cec_db(
        db_path,
        [
            {
                "delivery_id": "legacy-pend-1",
                "route_id": "status_board",
                "destination_id": "d1",
                "update_key": "board:alpha",
                "status": "pending",
                "next_retry_at": past_due,
                "message": OutboundMessage(
                    title="Board",
                    description="legacy pending update",
                    post_mode="update_or_create",
                    update_key="board:alpha",
                ).model_dump(mode="json"),
            }
        ],
    )

    sink = _RecorderSink()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path), delivery_retry_enabled=True),
        destinations={"d1": DestinationEntryConfig(plugin="w6_sink.dest")},
    )
    app = BridgeApp(cfg, plugins=[_SinkPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        migrated = await app.state.get_delivery_outbox_item("legacy-pend-1")
        assert migrated is not None
        assert migrated["revision"] >= 1
        assert await app.state.get_accepted_update_revision("d1", "board:alpha") is None

        summary = await app.process_delivery_retries()
        assert summary["delivered"] == 1
        assert len(sink.calls) == 1
        assert sink.calls[0][1].description == "legacy pending update"

        after = await app.state.get_delivery_outbox_item("legacy-pend-1")
        assert after is not None
        assert after["status"] == "delivered"
        assert await app.state.get_accepted_update_revision("d1", "board:alpha") == migrated[
            "revision"
        ]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_legacy_revision_zero_manual_retry_survives_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_manual.db"
    _create_legacy_e045cec_db(
        db_path,
        [
            {
                "delivery_id": "legacy-dlq-1",
                "route_id": "status_board",
                "destination_id": "d1",
                # Deliberately NULL update_key column to test JSON backfill too
                "update_key": None,
                "status": "dead_letter",
                "attempts": 4,
                "max_attempts": 4,
                "next_retry_at": None,
                "message": OutboundMessage(
                    title="Board",
                    description="legacy manual retry update",
                    post_mode="update_or_create",
                    update_key="board:beta",
                ).model_dump(mode="json"),
            }
        ],
    )

    sink = _RecorderSink()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path), delivery_retry_enabled=True),
        destinations={"d1": DestinationEntryConfig(plugin="w6_sink.dest")},
    )
    app = BridgeApp(cfg, plugins=[_SinkPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        migrated = await app.state.get_delivery_outbox_item("legacy-dlq-1")
        assert migrated is not None
        assert migrated["update_key"] == "board:beta"
        assert migrated["revision"] >= 1

        res = await app.retry_delivery_now("legacy-dlq-1")
        assert res["ok"] is True
        assert res["receipt"]["superseded"] is False
        assert len(sink.calls) == 1
        assert sink.calls[0][1].description == "legacy manual retry update"
        assert res["item"]["status"] == "delivered"
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W5-02 & EDB-W5-13: Shared DeliveryCoordinator & fail-closed ordering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reload_cannot_split_update_coordinator(tmp_path: Path) -> None:
    db_path = tmp_path / "reload_coord.db"
    entered_first = asyncio.Event()
    release_first = asyncio.Event()
    active_count = 0
    max_concurrent = 0
    delivered_bodies: list[str] = []

    async def _gated_handler(dest_id: str, msg: OutboundMessage) -> DeliveryReceipt:
        nonlocal active_count, max_concurrent
        active_count += 1
        max_concurrent = max(max_concurrent, active_count)
        try:
            if msg.description == "rev-1":
                entered_first.set()
                await release_first.wait()
            delivered_bodies.append(msg.description)
            return DeliveryReceipt(
                destination_id=dest_id,
                success=True,
                external_message_id="m1",
                updated=True,
                disposition="accepted",
            )
        finally:
            active_count -= 1

    shared_sink = _RecorderSink(_gated_handler)

    class _SharedSinkPlugin(BridgePlugin):
        plugin_id = "w6_shared"
        default_permissions = []

        async def initialize(self, ctx: PluginContext) -> None:
            return None

        def register(self, registry: PluginRegistry) -> None:
            registry.register_sink("w6_shared.dest", shared_sink)

    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path)),
        destinations={"d1": DestinationEntryConfig(plugin="w6_shared.dest")},
    )
    app = BridgeApp(cfg, plugins=[_SharedSinkPlugin()])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        old_pipeline = app.pipeline
        msg1 = OutboundMessage(
            title="Board", description="rev-1", post_mode="update_or_create", update_key="k1"
        )
        msg2 = OutboundMessage(
            title="Board", description="rev-2", post_mode="update_or_create", update_key="k1"
        )

        task1 = asyncio.create_task(old_pipeline.deliver_single("d1", msg1))
        await asyncio.wait_for(entered_first.wait(), timeout=2.0)

        # Hot-reload while delivery #1 is still in flight
        await app.reload(cfg)
        assert app.pipeline is not old_pipeline
        assert app.pipeline._coordinator is old_pipeline._coordinator

        # Launch delivery #2 through the newly reloaded Pipeline
        task2 = asyncio.create_task(app.pipeline.deliver_single("d1", msg2))
        await asyncio.sleep(0.05)
        # Delivery #2 must wait on the shared coordinator lock while #1 is in flight
        assert not task2.done()
        assert max_concurrent == 1

        release_first.set()
        r1, r2 = await asyncio.gather(task1, task2)
        assert r1.success is True
        assert r2.success is True
        assert max_concurrent == 1
        assert delivered_bodies == ["rev-1", "rev-2"]
        # EDB-W5-13: inactive lock entries are evicted cleanly
        assert len(app.pipeline._update_locks) == 0
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_revision_lookup_failure_blocks_stale_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "lookup_fail.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _RecorderSink()
        reg.register_sink("w6.dest", sink)
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
        )
        rev1 = await state.next_update_revision("d1", "uk1")
        rev2 = await state.next_update_revision("d1", "uk1")
        await state.record_accepted_update_revision("d1", "uk1", rev2)

        async def _boom(dest_id: str, update_key: str) -> int | None:
            raise RuntimeError("sqlite busy during revision lookup")

        monkeypatch.setattr(state, "get_accepted_update_revision", _boom)

        stale_msg = OutboundMessage(
            title="Stale",
            description="stale-payload",
            post_mode="update_or_create",
            update_key="uk1",
            idempotency_key="idem-stale-1",
        )
        receipt = await pipe.deliver_single("d1", stale_msg, revision=rev1)
        assert receipt.success is False
        assert receipt.disposition == "unresolved"
        assert len(sink.calls) == 0
        # Pre-send idempotency reservation was released cleanly
        assert await state.get_idempotency_lease("d1", "idem-stale-1") is None
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_revision_allocation_failure_preserves_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "alloc_fail.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _RecorderSink()
        reg.register_sink("w6.dest", sink)
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
        )

        orig_next = state.next_update_revision

        async def _fail_alloc(dest_id: str, update_key: str) -> int:
            raise RuntimeError("sqlite write failed")

        monkeypatch.setattr(state, "next_update_revision", _fail_alloc)
        msg = OutboundMessage(
            title="Ordered",
            description="ordered-update",
            post_mode="update_or_create",
            update_key="uk-alloc",
            idempotency_key="idem-alloc-1",
        )
        receipt = await pipe.deliver_single("d1", msg)
        assert receipt.success is False
        assert receipt.disposition == "unresolved"
        assert len(sink.calls) == 0
        assert await state.get_idempotency_lease("d1", "idem-alloc-1") is None

        # Once DB recovers, retrying allocates revision 1 and succeeds cleanly
        monkeypatch.setattr(state, "next_update_revision", orig_next)
        receipt_ok = await pipe.deliver_single("d1", msg)
        assert receipt_ok.success is True
        assert len(sink.calls) == 1
        assert await state.get_accepted_update_revision("d1", "uk-alloc") == 1
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_accepted_revision_write_failure_prevents_stale_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "write_fail.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _RecorderSink()
        reg.register_sink("w6.dest", sink)
        coord = DeliveryCoordinator()
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
            coordinator=coord,
        )
        rev1 = await state.next_update_revision("d1", "uk-floor")
        rev2 = await state.next_update_revision("d1", "uk-floor")

        async def _fail_record(dest_id: str, update_key: str, revision: int) -> int:
            raise RuntimeError("post-acceptance SQLite lock")

        monkeypatch.setattr(state, "record_accepted_update_revision", _fail_record)

        r2 = await pipe.deliver_single(
            "d1",
            OutboundMessage(
                title="Newer",
                description="newer",
                post_mode="update_or_create",
                update_key="uk-floor",
            ),
            revision=rev2,
        )
        assert r2.success is True
        assert r2.disposition == "accepted"
        assert len(sink.calls) == 1

        # Even though DB write failed, in-memory accepted floor must block stale rev1
        r1 = await pipe.deliver_single(
            "d1",
            OutboundMessage(
                title="Older",
                description="older",
                post_mode="update_or_create",
                update_key="uk-floor",
            ),
            revision=rev1,
        )
        assert r1.success is True
        assert r1.superseded is True
        assert len(sink.calls) == 1
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W5-03: Idempotency commit-cancellation & cleanup-fault safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_during_idempotency_commit_releases_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "cancel_commit.db")
    await state.initialize()
    try:
        reg = PluginRegistry()
        sink = _RecorderSink()
        reg.register_sink("w6.dest", sink)
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
        )

        orig_acquire = state.acquire_idempotency_lease

        async def _commit_then_cancel(
            dest_id: str, idem_key: str, owner_token: str
        ) -> tuple[bool, dict[str, Any] | None]:
            # Commit the reservation row to SQLite, then raise CancelledError before returning
            acquired, existing = await orig_acquire(dest_id, idem_key, owner_token)
            assert acquired is True
            raise asyncio.CancelledError()

        monkeypatch.setattr(state, "acquire_idempotency_lease", _commit_then_cancel)
        msg = OutboundMessage(
            title="Hello", description="hello", idempotency_key="idem-commit-cancel"
        )

        with pytest.raises(asyncio.CancelledError):
            await pipe.deliver_single("d1", msg)

        assert len(sink.calls) == 0
        # Orphaned 'reserved' lease must have been cleaned up
        assert await state.get_idempotency_lease("d1", "idem-commit-cancel") is None

        # Subsequent retry must succeed without hitting an orphaned reservation
        monkeypatch.setattr(state, "acquire_idempotency_lease", orig_acquire)
        receipt = await pipe.deliver_single("d1", msg)
        assert receipt.success is True
        assert len(sink.calls) == 1
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_idempotency_cleanup_fault_completes_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "waiter_fault.db")
    await state.initialize()
    try:
        entered_sink = asyncio.Event()

        async def _blocking_send(dest_id: str, msg: OutboundMessage) -> DeliveryReceipt:
            entered_sink.set()
            await asyncio.sleep(60)
            return DeliveryReceipt(destination_id=dest_id, success=True, disposition="accepted")

        reg = PluginRegistry()
        reg.register_sink("w6.dest", _RecorderSink(_blocking_send))
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
        )

        async def _faulty_uncertain(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("sqlite I/O error during cleanup")

        monkeypatch.setattr(state, "mark_idempotency_uncertain", _faulty_uncertain)

        msg = OutboundMessage(
            title="Dup", description="dup-test", idempotency_key="idem-waiter-1"
        )
        owner = asyncio.create_task(pipe.deliver_single("d1", msg))
        await asyncio.wait_for(entered_sink.wait(), timeout=2.0)

        waiter = asyncio.create_task(pipe.deliver_single("d1", msg))
        await asyncio.sleep(0.05)
        assert not waiter.done()

        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        # Waiter MUST resolve promptly even though DB cleanup raised RuntimeError
        waiter_receipt = await asyncio.wait_for(waiter, timeout=2.0)
        assert waiter_receipt.success is False
        assert waiter_receipt.disposition == "uncertain"
        assert len(pipe._idem_waiters) == 0
        assert len(pipe._idem_locks) == 0
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W5-04: Discord 2xx response body read fault must never re-POST
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_2xx_body_timeout_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "wh_2xx.db")
    await state.initialize()
    try:
        calls = 0

        class _FakeResp:
            status = 200
            headers: dict[str, str] = {}

            async def text(self) -> str:
                raise TimeoutError("timed out reading 200 response body")

            async def json(self) -> dict[str, Any]:
                raise AssertionError("json() should not be reached after text() timeout")

        @contextlib.asynccontextmanager
        async def _fake_safe_request(*args: Any, **kwargs: Any):
            nonlocal calls
            calls += 1
            yield _FakeResp()

        monkeypatch.setattr("edbridge.plugins.discord.webhook.safe_request", _fake_safe_request)
        async with aiohttp.ClientSession() as session:
            sink = DiscordWebhookSink(_make_discord_ctx(state), session)
            receipt = await sink.send(
                OutboundMessage(title="T", description="B"),
                destination_id="wh1",
                settings={
                    "webhook_url": "https://discord.com/api/webhooks/1/tok",
                    "max_retries": 3,
                },
            )
        assert receipt.success is True
        assert receipt.disposition == "accepted"
        assert calls == 1
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_bot_2xx_body_timeout_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "bot_2xx.db")
    await state.initialize()
    try:
        calls = 0

        class _FakeResp:
            status = 200
            headers: dict[str, str] = {}

            async def text(self) -> str:
                raise aiohttp.ClientPayloadError("connection reset reading 200 body")

            async def json(self) -> dict[str, Any]:
                raise AssertionError("json() should not be reached")

        @contextlib.asynccontextmanager
        async def _fake_safe_request(*args: Any, **kwargs: Any):
            nonlocal calls
            calls += 1
            yield _FakeResp()

        monkeypatch.setattr("edbridge.plugins.discord.app_sink.safe_request", _fake_safe_request)
        async with aiohttp.ClientSession() as session:
            sink = DiscordAppSink(_make_discord_ctx(state), session)
            receipt = await sink.send(
                OutboundMessage(title="T", description="B"),
                destination_id="bot1",
                settings={"channel_id": "123456", "bot_token": "tok", "max_retries": 3},
            )
        assert receipt.success is True
        assert receipt.disposition == "accepted"
        assert calls == 1
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W5-05: Outbox finalize failure never blindly re-delivers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbox_finalize_failure_never_blindly_redelivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "outbox_finalize.db"
    sink = _RecorderSink()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path), delivery_retry_enabled=True),
        destinations={"d1": DestinationEntryConfig(plugin="w6_sink.dest")},
    )
    app = BridgeApp(cfg, plugins=[_SinkPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        past_due = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        # Message with NO caller-supplied idempotency_key
        did1 = await app.state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict=OutboundMessage(
                title="NoKey", description="once-only"
            ).model_dump(mode="json"),
            error="initial network error",
            max_attempts=4,
            next_retry_at=past_due,
        )

        orig_mark_delivered = app.state.mark_delivery_delivered

        async def _fail_finalize(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("sqlite busy during finalize")

        monkeypatch.setattr(app.state, "mark_delivery_delivered", _fail_finalize)

        # First retry delivers externally once, records idempotency accepted, then finalize fails
        await app.process_delivery_retries()
        assert len(sink.calls) == 1

        # Restore finalize and simulate lease expiry -> stale recovery reconciles to 'delivered'
        monkeypatch.setattr(app.state, "mark_delivery_delivered", orig_mark_delivered)
        future_iso = (datetime.now(UTC) + timedelta(minutes=15)).isoformat()
        await app.process_delivery_retries(now_iso=future_iso)

        # External sink must NOT have been called a second time
        assert len(sink.calls) == 1
        item1 = await app.state.get_delivery_outbox_item(did1)
        assert item1 is not None
        assert item1["status"] == "delivered"

        # Case 2: sending_started_at set without accepted idempotency -> transitions to 'uncertain'
        did2 = await app.state.enqueue_delivery_retry(
            route_id="r1",
            destination_id="d1",
            message_dict=OutboundMessage(
                title="Crash", description="mid-flight"
            ).model_dump(mode="json"),
            error="initial error",
            max_attempts=4,
            next_retry_at=past_due,
        )
        claimed = await app.state.claim_due_deliveries(limit=1)
        assert len(claimed) == 1 and claimed[0]["delivery_id"] == did2
        assert await app.state.mark_delivery_sending(
            did2,
            lease_owner=claimed[0]["lease_owner"],
            lease_generation=claimed[0]["lease_generation"],
        )

        # Simulate crash & lease expiry -> must move to 'uncertain', NEVER re-send
        await app.process_delivery_retries(now_iso=future_iso)
        assert len(sink.calls) == 1
        item2 = await app.state.get_delivery_outbox_item(did2)
        assert item2 is not None
        assert item2["status"] == "uncertain"
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W5-06: Partial batch recovery & debounced handoff recovery timer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_batch_recovery_skips_accepted_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "partial_batch.db")
    await state.initialize()
    timers = TimerService()
    bus = EventBus()
    await bus.start()
    try:
        dest_ok_calls = 0
        dest_fail_calls = 0
        fail_dest2 = True

        async def _sink_handler(dest_id: str, msg: OutboundMessage) -> DeliveryReceipt:
            nonlocal dest_ok_calls, dest_fail_calls
            if dest_id == "dest_ok":
                dest_ok_calls += 1
                return DeliveryReceipt(
                    destination_id=dest_id, success=True, disposition="accepted"
                )
            dest_fail_calls += 1
            if fail_dest2:
                return DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error="dest2 down",
                    disposition="unresolved",
                )
            return DeliveryReceipt(destination_id=dest_id, success=True, disposition="accepted")

        reg = PluginRegistry()
        reg.register_sink("w6.dest", _RecorderSink(_sink_handler))
        reg.register_formatter("w6_fmt", _SimpleFormatter())

        route = RouteEntryConfig(
            mode="event_driven",
            debounce_seconds=10.0,
            filters=RouteFilterConfig(event_types=["test.*"]),
            formatter="w6_fmt",
            destinations=["dest_ok", "dest_fail"],
        )
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {
                "dest_ok": DestinationEntryConfig(plugin="w6.dest"),
                "dest_fail": DestinationEntryConfig(plugin="w6.dest"),
            },
            state,
            retry_enabled=True,
        )
        sched = RouteScheduler({"r_batch": route}, bus, timers, pipe, reg, TargetRegistry(), state)

        ev1 = InternalEvent(event_type="test.ev", source_id="s1", data={"body": "ev1"})
        await state.buffer_event("r_batch", ev1.model_dump_json())

        # Cause outbox enqueue to fail on flush #1 so dest_fail is unresolved and batch is retained
        orig_enq = state.enqueue_delivery_retry_with_status

        async def _fail_enq(*args: Any, **kwargs: Any) -> tuple[str, str]:
            raise RuntimeError("outbox db temporarily unavailable")

        monkeypatch.setattr(state, "enqueue_delivery_retry_with_status", _fail_enq)
        res1 = await sched._flush_buffer("r_batch", route, TriggerMode.EVENT_DRIVEN)
        assert res1.status == "partial"
        assert dest_ok_calls == 1
        assert dest_fail_calls == 1
        assert await state.count_buffered_events("r_batch") == 1

        # Even if another event arrives while retained, flushing replays the retained snapshot first
        ev2 = InternalEvent(event_type="test.ev", source_id="s1", data={"body": "ev2"})
        await state.buffer_event("r_batch", ev2.model_dump_json())

        # Restore outbox & dest_fail
        monkeypatch.setattr(state, "enqueue_delivery_retry_with_status", orig_enq)
        fail_dest2 = False
        res2 = await sched._flush_buffer("r_batch", route, TriggerMode.EVENT_DRIVEN)
        assert res2.status == "ok"
        # dest_ok was skipped via deterministic batch_idempotency_prefix -> STILL 1 external call!
        assert dest_ok_calls == 1
        assert dest_fail_calls == 2
        # Only ev2 remains in buffer now
        assert await state.count_buffered_events("r_batch") == 1
    finally:
        await bus.stop()
        await timers.stop_all()
        await state.close()


@pytest.mark.asyncio
async def test_failed_debounce_handoff_schedules_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "debounce_recover.db")
    await state.initialize()
    timers = TimerService()
    bus = EventBus()
    await bus.start()
    try:
        attempts = 0
        delivered_event = asyncio.Event()
        orig_enq = state.enqueue_delivery_retry_with_status
        outbox_broken = True

        async def _flaky_enq(*args: Any, **kwargs: Any) -> tuple[str, str]:
            if outbox_broken:
                raise RuntimeError("outbox unavailable")
            return await orig_enq(*args, **kwargs)

        monkeypatch.setattr(state, "enqueue_delivery_retry_with_status", _flaky_enq)

        async def _flaky_sink(dest_id: str, msg: OutboundMessage) -> DeliveryReceipt:
            nonlocal attempts, outbox_broken
            attempts += 1
            if attempts == 1:
                return DeliveryReceipt(
                    destination_id=dest_id,
                    success=False,
                    error="transient outage",
                    disposition="unresolved",
                )
            outbox_broken = False
            delivered_event.set()
            return DeliveryReceipt(destination_id=dest_id, success=True, disposition="accepted")

        reg = PluginRegistry()
        reg.register_sink("w6.dest", _RecorderSink(_flaky_sink))
        reg.register_formatter("w6_fmt", _SimpleFormatter())

        route = RouteEntryConfig(
            mode="event_driven",
            debounce_seconds=0.05,
            filters=RouteFilterConfig(event_types=["test.*"]),
            formatter="w6_fmt",
            destinations=["d1"],
        )
        pipe = Pipeline(
            reg,
            TargetRegistry(),
            {"d1": DestinationEntryConfig(plugin="w6.dest")},
            state,
            retry_enabled=True,
        )
        sched = RouteScheduler({"r_deb": route}, bus, timers, pipe, reg, TargetRegistry(), state)
        await sched.start()

        # Publish ONE event and send NO further events
        await bus.publish(InternalEvent(event_type="test.ev", source_id="s1", data={"body": "one"}))
        # Recovery timer must automatically retry and deliver without a second event or restart
        await asyncio.wait_for(delivered_event.wait(), timeout=3.0)
        # Wait briefly for post-delivery buffer delete
        for _ in range(30):
            if await state.count_buffered_events("r_deb") == 0:
                break
            await asyncio.sleep(0.02)
        assert attempts >= 2
        assert await state.count_buffered_events("r_deb") == 0
    finally:
        await sched.stop()
        await bus.stop()
        await timers.stop_all()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W5-07: Discord 45s rate limit survives default 30s EventBus timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discord_45_second_limit_survives_default_bus_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "rl45.db")
    await state.initialize()
    timers = TimerService()
    # Explicit default 30.0s EventBus handler timeout
    bus = EventBus(handler_timeout_seconds=30.0)
    await bus.start()
    try:

        class _Fake429Resp:
            status = 429
            headers = {"Retry-After": "45"}

            async def text(self) -> str:
                return json.dumps({"retry_after": 45.0, "message": "You are being rate limited."})

            async def json(self) -> dict[str, Any]:
                return {"retry_after": 45.0, "message": "You are being rate limited."}

        @contextlib.asynccontextmanager
        async def _fake_safe_request(*args: Any, **kwargs: Any):
            yield _Fake429Resp()

        monkeypatch.setattr("edbridge.plugins.discord.webhook.safe_request", _fake_safe_request)
        monkeypatch.setattr("edbridge.plugins.discord.app_sink.safe_request", _fake_safe_request)

        async with aiohttp.ClientSession() as session:
            wh_sink = DiscordWebhookSink(_make_discord_ctx(state), session)
            bot_sink = DiscordAppSink(_make_discord_ctx(state), session)

            reg = PluginRegistry()
            reg.register_sink("discord.webhook", wh_sink)
            reg.register_sink("discord.app", bot_sink)
            reg.register_formatter("w6_fmt", _SimpleFormatter())

            route = RouteEntryConfig(
                mode="event_driven",
                filters=RouteFilterConfig(event_types=["rl.*"]),
                formatter="w6_fmt",
                destinations=["wh1", "bot1"],
            )
            pipe = Pipeline(
                reg,
                TargetRegistry(),
                {
                    "wh1": DestinationEntryConfig(
                        plugin="discord.webhook",
                        settings={"webhook_url": "https://discord.com/api/webhooks/1/tok"},
                    ),
                    "bot1": DestinationEntryConfig(
                        plugin="discord.app",
                        settings={"channel_id": "123", "bot_token": "tok"},
                    ),
                },
                state,
                retry_enabled=True,
                retry_backoff_seconds=[10, 60],
            )
            sched = RouteScheduler({"r_rl": route}, bus, timers, pipe, reg, TargetRegistry(), state)
            await sched.start()
            try:
                t0 = time.monotonic()
                await bus.publish(InternalEvent(event_type="rl.test", source_id="s1"))
                await asyncio.wait_for(bus.drain(), timeout=5.0)
                elapsed = time.monotonic() - t0
                assert elapsed < 3.0
                assert bus.timeout_count == 0

                items = await state.list_delivery_outbox(statuses=["pending"])
                assert len(items) == 2
                now = datetime.now(UTC)
                for item in items:
                    assert item["next_retry_at"] is not None
                    nra = datetime.fromisoformat(item["next_retry_at"])
                    # Must respect Discord's 45s Retry-After (>= 40s from now)
                    assert (nra - now).total_seconds() >= 40.0
            finally:
                await sched.stop()
    finally:
        await bus.stop()
        await timers.stop_all()
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W5-08: Cancellation-safe pack activation & config reload rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_pack_activation_restores_previous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    src_tmp = tmp_path / "pack_src"
    src_tmp.mkdir()
    v1_bytes = _make_pack_bytes("demo_pack", "1.0.0", src_tmp)
    v2_bytes = _make_pack_bytes("demo_pack", "2.0.0", src_tmp)

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "pack_cancel.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    app = BridgeApp(cfg)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        res1 = await app.install_ebpack(v1_bytes, overwrite=True)
        assert res1["ok"] is True
        assert app.packs.get("demo_pack") is not None
        assert app.packs.get("demo_pack").manifest.pack.version == "1.0.0"

        orig_reload = app._reload_unlocked
        reload_calls = 0

        async def _cancel_first_reload(new_cfg: BridgeConfig, **kwargs: Any) -> None:
            nonlocal reload_calls
            reload_calls += 1
            if reload_calls == 1:
                raise asyncio.CancelledError()
            await orig_reload(new_cfg, **kwargs)

        monkeypatch.setattr(app, "_reload_unlocked", _cancel_first_reload)

        with pytest.raises(asyncio.CancelledError):
            await app.install_ebpack(v2_bytes, overwrite=True)

        assert reload_calls == 2
        loaded = app.packs.get("demo_pack")
        assert loaded is not None
        assert loaded.manifest.pack.version == "1.0.0"
        assert (packs_dir / "demo_pack.ebpack").read_bytes() == v1_bytes
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_cancelled_config_reload_restores_previous_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "app": {
                    "name": "BeforeCancel",
                    "database_path": str(tmp_path / "cfg_cancel.db"),
                },
                "interfaces": {"http": {"auth_mode": "local"}},
                "routes": {},
            }
        ),
        encoding="utf-8",
    )
    cfg = BridgeConfig(
        app=AppSettings(name="BeforeCancel", database_path=str(tmp_path / "cfg_cancel.db")),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")),
    )
    app = BridgeApp(cfg, config_path=cfg_path)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        web_app = create_web_app(app)
        orig_reload = app.reload
        reload_calls = 0

        async def _cancel_first(new_cfg: BridgeConfig) -> None:
            nonlocal reload_calls
            reload_calls += 1
            if reload_calls == 1:
                raise asyncio.CancelledError()
            await orig_reload(new_cfg)

        monkeypatch.setattr(app, "reload", _cancel_first)

        # Trigger _save_and_reload via aiohttp TestClient and expect rollback on CancelledError
        async with TestClient(TestServer(web_app)) as client:
            # Server task cancels inside handler -> connection drops or 500; rollback must finish
            with contextlib.suppress(Exception):
                await client.put(
                    "/api/v1/config/routes/new_route",
                    json={"mode": "manual", "formatter": "w6_fmt", "destinations": []},
                )
        # Allow shielded rollback to settle if client closed early
        await asyncio.sleep(0.05)

        assert reload_calls >= 2
        assert "new_route" not in app.config.routes
        on_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert "new_route" not in (on_disk.get("routes") or {})
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W5-09: Shutdown accounts for blocked publishers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_accounts_for_blocked_publishers() -> None:
    bus = EventBus(maxsize=1, max_concurrency=1)
    await bus.start()
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    delivered_ids: list[str] = []

    async def _slow_handler(ev: InternalEvent) -> None:
        handler_started.set()
        await release_handler.wait()
        delivered_ids.append(ev.event_id)

    bus.subscribe("blk.*", _slow_handler, owner_id="test")

    ev1 = InternalEvent(event_type="blk.1", source_id="s")
    ev2 = InternalEvent(event_type="blk.2", source_id="s")
    ev3 = InternalEvent(event_type="blk.3", source_id="s")
    ev4 = InternalEvent(event_type="blk.4", source_id="s")

    # ev1 occupies the single concurrency slot; ev2 is dequeued waiting for semaphore;
    # ev3 fills the maxsize=1 queue; ev4 blocks inside publish() waiting for queue space.
    await bus.publish(ev1)
    await asyncio.wait_for(handler_started.wait(), timeout=2.0)
    await bus.publish(ev2)
    await asyncio.sleep(0.02)
    await bus.publish(ev3)

    pub4_task = asyncio.create_task(bus.publish(ev4))
    await asyncio.sleep(0.05)
    assert not pub4_task.done()

    undelivered = await bus.stop(drain_timeout=0.05)
    undelivered_ids = {e.event_id for e in undelivered}

    # ev4 must be explicitly rejected (RuntimeError) — never silently lost!
    pub4_accepted = False
    try:
        await asyncio.wait_for(pub4_task, timeout=2.0)
        pub4_accepted = True
    except RuntimeError:
        pub4_accepted = False

    assert pub4_accepted is False
    assert ev1.event_id in undelivered_ids
    assert ev2.event_id in undelivered_ids
    assert ev3.event_id in undelivered_ids
    assert bus.pending_count == 0


# ---------------------------------------------------------------------------
# EDB-W5-10: Runtime auth_mode reload revalidates active HTTP listener
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_auth_change_revalidates_active_listener(tmp_path: Path) -> None:
    cfg_path = tmp_path / "auth_reval.yaml"
    db_path = tmp_path / "auth_reval.db"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "app": {"database_path": str(db_path)},
                "interfaces": {
                    "http": {
                        "host": "0.0.0.0",
                        "port": 8765,
                        "auth_mode": "remote",
                        "api_token": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path)),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(host="0.0.0.0", port=8765, auth_mode="remote", api_token="")
        ),
    )
    app = BridgeApp(cfg, config_path=cfg_path)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        admin = await app.auth.create_user("admin", "secret123", role=Role.ADMIN)
        sess_tok = await app.auth.create_session(admin.user_id)
        # Simulate live HttpControlInterface bound on non-loopback 0.0.0.0
        app.set_active_http_listener("0.0.0.0", fallback_api_token="")

        web_app = create_web_app(app)
        async with TestClient(TestServer(web_app)) as client:
            resp = await client.patch(
                "/api/v1/auth/mode",
                json={"auth_mode": "local"},
                cookies={"edbridge_session": sess_tok},
            )
            assert resp.status == 400
            data = await resp.json()
            assert "local" in data.get("error", "").lower()

        assert app.config.interfaces.http.auth_mode == "remote"
        on_disk = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert on_disk["interfaces"]["http"]["auth_mode"] == "remote"
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W5-12 & EDB-W5-11: Uncertain receipt non-retry & operator queue visibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_uncertain_receipt_is_not_automatically_retried(tmp_path: Path) -> None:
    db_path = tmp_path / "uncertain_noretry.db"
    sink = _RecorderSink(
        lambda dest_id, msg: DeliveryReceipt(
            destination_id=dest_id,
            success=False,
            error="socket reset after request transmitted",
            disposition="uncertain",
        )
    )
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path), delivery_retry_enabled=True),
        destinations={"d1": DestinationEntryConfig(plugin="w6_sink.dest")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                formatter="w6_fmt",
                destinations=["d1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[_SinkPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        msg = OutboundMessage(
            title="Uncertain", description="maybe sent", idempotency_key="idem-uncertain-1"
        )
        res = await app.pipeline._send_one(
            sink,
            "d1",
            {},
            msg,
            [],
            route_id="r1",
            enqueue_on_failure=True,
        )
        assert res.success is False
        assert res.disposition == "uncertain"
        assert res.delivery_id is not None
        assert len(sink.calls) == 1

        # Idempotency lease must remain in 'uncertain' state (NOT released)
        idem = await app.state.get_idempotency_lease("d1", "idem-uncertain-1")
        assert idem is not None
        assert idem["state"] == "uncertain"

        # Outbox item must be 'uncertain' with next_retry_at=None
        row = await app.state.get_delivery_outbox_item(res.delivery_id)
        assert row is not None
        assert row["status"] == "uncertain"
        assert row["next_retry_at"] is None

        # Background retry worker must NOT automatically retry it
        future_iso = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        summary = await app.process_delivery_retries(now_iso=future_iso)
        assert summary["processed"] == 0
        assert len(sink.calls) == 1
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_uncertain_delivery_visible_in_operator_queue(tmp_path: Path) -> None:
    db_path = tmp_path / "uncertain_queue.db"
    sink = _RecorderSink()
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path), delivery_retry_enabled=True),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")),
        destinations={"d1": DestinationEntryConfig(plugin="w6_sink.dest")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                formatter="w6_fmt",
                destinations=["d1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[_SinkPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        did, st = await app.state.enqueue_delivery_retry_with_status(
            route_id="r1",
            destination_id="d1",
            message_dict=OutboundMessage(
                title="CheckMe", description="uncertain item"
            ).model_dump(mode="json"),
            error="interrupted in flight",
            max_attempts=4,
            next_retry_at=None,
            status_override="uncertain",
        )
        assert st == "uncertain"
        await app.refresh_outbox_counts()

        web_app = create_web_app(app)
        async with TestClient(TestServer(web_app)) as client:
            st_resp = await client.get("/api/v1/status")
            assert st_resp.status == 200
            st_data = await st_resp.json()
            assert st_data["uncertain_deliveries"] == 1

            # Default /api/v1/deliveries (no status param) MUST include uncertain deliveries
            list_resp = await client.get("/api/v1/deliveries")
            assert list_resp.status == 200
            list_data = await list_resp.json()
            assert list_data["counts"]["uncertain"] == 1
            assert any(
                d["delivery_id"] == did and d["status"] == "uncertain"
                for d in list_data["deliveries"]
            )

            # Operator can explicitly dismiss an uncertain delivery after verification
            del_resp = await client.delete(f"/api/v1/deliveries/{did}")
            assert del_resp.status == 200
            del_data = await del_resp.json()
            assert del_data["ok"] is True

            after_resp = await client.get("/api/v1/deliveries")
            after_data = await after_resp.json()
            assert after_data["counts"]["uncertain"] == 0
    finally:
        await app.shutdown()
