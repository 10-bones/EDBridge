"""Wave 7 regression tests: outbox-first, single-sender delivery.

Each test maps to a Codex Astra Wave 6 finding (EDB-W6-xx) and asserts that the reproduced defect
no longer occurs, or covers one of the four Wave 7 delivery invariants directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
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
    load_config,
)
from edbridge.core.config_manager import ensure_default_config
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.interfaces import BridgePlugin, EventSink, MessageFormatter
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
from edbridge.core.timers import TimerService
from edbridge.extensions import get_builtin_extensions
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins
from edbridge.plugins.discord.app_sink import DiscordAppSink
from edbridge.plugins.discord.webhook import DiscordWebhookSink

SRC = Path(__file__).resolve().parents[2] / "src" / "edbridge"


class _PerEventFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [self._m(event)]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [self._m(e) for e in events]

    @staticmethod
    def _m(e: InternalEvent) -> OutboundMessage:
        return OutboundMessage(title="E", description=str(e.data.get("body")))


class _Sink(EventSink):
    def __init__(self, handler: Any = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.handler = handler

    async def send(  # type: ignore[override]
        self, message: OutboundMessage, *, destination_id: str, settings: Any, events: Any = None
    ) -> DeliveryReceipt:
        self.calls.append((destination_id, message.description or ""))
        if self.handler is not None:
            res = self.handler(destination_id, message)
            if asyncio.iscoroutine(res):
                res = await res
            if res is not None:
                return res
        return DeliveryReceipt(destination_id=destination_id, success=True, disposition="accepted")


_LAST_SINK: list[_Sink] = []


class _Plugin(BridgePlugin):
    plugin_id = "w7"
    default_permissions = []

    def __init__(self, sink: _Sink | None = None) -> None:
        # BridgeApp.reload() re-instantiates plugins without arguments; reuse the last sink.
        if sink is not None:
            _LAST_SINK[:] = [sink]
        self.sink = sink or _LAST_SINK[0]

    async def initialize(self, ctx: PluginContext) -> None:
        return None

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("w7.dest", self.sink)
        registry.register_formatter("w7_fmt", _PerEventFormatter())


def _cfg(db: Path, **kw: Any) -> BridgeConfig:
    return BridgeConfig(
        app=AppSettings(database_path=str(db), delivery_retry_enabled=True),
        destinations=kw.pop("destinations", {"d1": DestinationEntryConfig(plugin="w7.dest")}),
        **kw,
    )


def _two_dests() -> dict[str, DestinationEntryConfig]:
    return {
        "d1": DestinationEntryConfig(plugin="w7.dest"),
        "d2": DestinationEntryConfig(plugin="w7.dest"),
    }


def _upd(desc: str, uk: str = "board") -> dict[str, Any]:
    return OutboundMessage(
        title="B", description=desc, post_mode="update_or_create", update_key=uk
    ).model_dump(mode="json")


def _ev(body: str) -> str:
    return InternalEvent(source_id="s", event_type="t.x", data={"body": body}).model_dump_json()


def _wave5_db(path: Path, rows: list[dict[str, Any]]) -> None:
    """Wave-5/6 shaped outbox (revision + lease columns, no send marker / claim version)."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE delivery_outbox (
            delivery_id TEXT PRIMARY KEY, route_id TEXT NOT NULL, destination_id TEXT NOT NULL,
            message_json TEXT NOT NULL, events_json TEXT, update_key TEXT,
            revision INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 1, max_attempts INTEGER NOT NULL DEFAULT 4,
            next_retry_at TEXT, last_error TEXT, lease_owner TEXT,
            lease_generation INTEGER NOT NULL DEFAULT 0, lease_until TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        """
    )
    for r in rows:
        conn.execute(
            "INSERT INTO delivery_outbox (delivery_id, route_id, destination_id, message_json,"
            " update_key, status, attempts, max_attempts, next_retry_at, last_error,"
            " lease_owner, lease_generation, lease_until, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["id"],
                "r1",
                "d1",
                json.dumps(r["msg"]),
                r.get("uk"),
                r["status"],
                1,
                4,
                r.get("next"),
                "err",
                r.get("owner"),
                r.get("gen", 0),
                r.get("lease_until"),
                r["created"],
                r["created"],
            ),
        )
    conn.commit()
    conn.close()


def _discord_ctx(state: StateStore) -> PluginContext:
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


# ---------------------------------------------------------------------------
# EDB-W6-01: mixed-generation legacy rows must not let older content win
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_01_legacy_duplicate_updates_collapse_to_newest(tmp_path: Path) -> None:
    db = tmp_path / "w701.db"
    _wave5_db(
        db,
        [
            {"id": "old", "msg": _upd("older"), "uk": "board", "status": "dead_letter",
             "created": "2026-01-01T00:00:00+00:00"},
            {"id": "new", "msg": _upd("newer"), "uk": "board", "status": "dead_letter",
             "created": "2026-01-02T00:00:00+00:00"},
        ],
    )
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        await app.retry_delivery_now("new")
        res_old = await app.retry_delivery_now("old")
        assert [c[1] for c in sink.calls] == ["newer"]
        assert res_old["ok"] is False
        old = await app.state.get_delivery_outbox_item("old")
        assert old is not None and old["status"] == "dismissed"
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-02: an inherited (pre-Wave-7) processing row is never blindly re-sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_02_inherited_processing_row_becomes_uncertain(tmp_path: Path) -> None:
    db = tmp_path / "w702.db"
    expired = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    _wave5_db(
        db,
        [{"id": "p1", "msg": OutboundMessage(title="T", description="once").model_dump(mode="json"),
          "status": "processing", "owner": "wave5-worker", "gen": 1, "lease_until": expired,
          "created": expired}],
    )
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        await app.process_delivery_retries()
        assert sink.calls == []
        row = await app.state.get_delivery_outbox_item("p1")
        assert row is not None and row["status"] == "uncertain"

        # Verified operator reconciliation: resend delivers exactly once
        res = await app.reconcile_delivery("p1", "resend")
        assert res["ok"] is True
        assert [c[1] for c in sink.calls] == ["once"]
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-03 / W6-11: newest content wins across restart; no unbounded in-memory state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_03_newest_update_wins_across_restart(tmp_path: Path) -> None:
    db = tmp_path / "w703.db"
    sink = _Sink()
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        await app.state.enqueue_delivery_retry(
            route_id="r1", destination_id="d1", message_dict=_upd("A-old"), error="x",
            next_retry_at=future, update_key="board",
        )
        await app.pipeline.deliver_single("d1", OutboundMessage.model_validate(_upd("B-new")))
    finally:
        await app.shutdown()

    app2 = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app2.startup(start_sources=False, start_interfaces=False)
    try:
        await app2.process_delivery_retries(
            now_iso=(datetime.now(UTC) + timedelta(hours=2)).isoformat()
        )
        bodies = [c[1] for c in sink.calls]
        assert "A-old" not in bodies
        assert bodies[-1] == "B-new"
    finally:
        await app2.shutdown()


@pytest.mark.asyncio
async def test_w6_11_no_unbounded_per_key_memory(tmp_path: Path) -> None:
    db = tmp_path / "w711.db"
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        for i in range(75):
            await app.pipeline.deliver_single(
                "d1", OutboundMessage.model_validate(_upd(f"v{i}", uk=f"k{i}"))
            )
        assert len(sink.calls) == 75
        assert not hasattr(app.pipeline, "_coordinator")
        assert len(app.pipeline._active_deliveries) == 0
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-04: a transient lookup failure never silently drops live work
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_04_lookup_failure_still_records_and_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w704.db"
    sink = _Sink()
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1"],
        post_mode="update_or_create", update_key="board",
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    app = BridgeApp(_cfg(db, routes={"r1": route}), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        async def _boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("sqlite busy")

        monkeypatch.setattr(app.state, "get_posted_message", _boom)
        ev = InternalEvent(source_id="s", event_type="t.x", data={"body": "live"})
        res = await app.pipeline.execute("r1", route, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert res.outbox_recorded is True
        [row] = await app.state.list_delivery_outbox()
        assert row["status"] == "delivered"
        assert sink.calls == [("d1", "live")]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_w6_04_outbox_write_failure_is_reported_not_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w704b.db"
    sink = _Sink()
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1"],
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    app = BridgeApp(_cfg(db, routes={"r1": route}), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        async def _boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("disk full")

        monkeypatch.setattr(app.state, "enqueue_outbound", _boom)
        ev = InternalEvent(source_id="s", event_type="t.x", data={"body": "live"})
        res = await app.pipeline.execute("r1", route, [ev], trigger_mode=TriggerMode.EVENT_DRIVEN)
        assert res.status == "error"
        assert res.outbox_recorded is False
        assert sink.calls == []
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-05: a partial batch is never duplicated across reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_05_partial_batch_not_duplicated_across_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w705.db"
    fail_d2 = True

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt | None:
        if dest == "d2" and fail_d2:
            return DeliveryReceipt(destination_id=dest, success=False, error="down")
        return None

    sink = _Sink(_h)
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1", "d2"], debounce_seconds=60,
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    cfg = _cfg(db, routes={"r1": route}, destinations=_two_dests())
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        fp_r1 = app.scheduler._binding_fingerprint("r1", route)
        await app.state.buffer_event("r1", _ev("A"), binding_fingerprint=fp_r1)
        orig = app.state.enqueue_outbound

        async def _boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("outbox unavailable")

        monkeypatch.setattr(app.state, "enqueue_outbound", _boom)
        await app.scheduler._flush_buffer("r1", route, TriggerMode.EVENT_DRIVEN)
        monkeypatch.setattr(app.state, "enqueue_outbound", orig)
        await app.state.buffer_event("r1", _ev("B"), binding_fingerprint=fp_r1)
        await app.reload(cfg)
        await app.scheduler._flush_buffer("r1", route, TriggerMode.EVENT_DRIVEN)
        fail_d2 = False
        await app.process_delivery_retries(
            now_iso=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
        )
        d1 = sorted(c[1] for c in sink.calls if c[0] == "d1")
        d2_ok = sorted(c[1] for c in sink.calls if c[0] == "d2")
        assert d1 == ["A", "B"]
        assert set(d2_ok) == {"A", "B"}
        assert await app.state.count_buffered_events("r1") == 0
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-06: partial batch respects retry_after; one outbox row per intent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_06_partial_batch_respects_retry_after(tmp_path: Path) -> None:
    db = tmp_path / "w706.db"

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        if dest == "d1":
            return DeliveryReceipt(
                destination_id=dest, success=False, error="429", retry_after_seconds=45.0
            )
        return DeliveryReceipt(destination_id=dest, success=False, error="down")

    sink = _Sink(_h)
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1", "d2"],
        debounce_seconds=0.05, filters=RouteFilterConfig(event_types=["t.*"]),
    )
    app = BridgeApp(
        _cfg(db, routes={"r1": route}, destinations=_two_dests()), plugins=[_Plugin(sink)]
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        fp_r1 = app.scheduler._binding_fingerprint("r1", route)
        await app.state.buffer_event("r1", _ev("A"), binding_fingerprint=fp_r1)
        app.scheduler._schedule_debounce("r1", route)
        await asyncio.sleep(0.6)
        d1 = [c for c in sink.calls if c[0] == "d1"]
        assert len(d1) == 1, sink.calls
        rows = await app.state.list_delivery_outbox()
        assert len(rows) == 2
        d1_row = next(r for r in rows if r["destination_id"] == "d1")
        assert d1_row["status"] == "pending"
        min_next = datetime.now(UTC) + timedelta(seconds=40)
        assert datetime.fromisoformat(d1_row["next_retry_at"]) >= min_next
        assert await app.state.count_buffered_events("r1") == 0
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-07: recorded uncertainty never blocks later batches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_07_uncertainty_does_not_starve_later_batches(tmp_path: Path) -> None:
    db = tmp_path / "w707.db"
    first = True

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt | None:
        nonlocal first
        if first:
            first = False
            return DeliveryReceipt(
                destination_id=dest, success=False, error="?", disposition="uncertain"
            )
        return None

    sink = _Sink(_h)
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1"], debounce_seconds=60,
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    app = BridgeApp(_cfg(db, routes={"r1": route}), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        fp_r1 = app.scheduler._binding_fingerprint("r1", route)
        await app.state.buffer_event("r1", _ev("A"), binding_fingerprint=fp_r1)
        await app.scheduler._flush_buffer("r1", route, TriggerMode.EVENT_DRIVEN)
        await app.state.buffer_event("r1", _ev("B"), binding_fingerprint=fp_r1)
        await app.scheduler._flush_buffer("r1", route, TriggerMode.EVENT_DRIVEN)
        counts = await app.state.count_delivery_outbox()
        assert counts["uncertain"] == 1
        assert await app.state.count_buffered_events("r1") == 0
        assert [c[1] for c in sink.calls] == ["A", "B"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_w6_07_cancelled_buffered_send_is_reconcilable(tmp_path: Path) -> None:
    db = tmp_path / "w707b.db"
    entered = asyncio.Event()

    async def _block(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        entered.set()
        await asyncio.sleep(60)
        return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")

    sink = _Sink(_block)
    route = RouteEntryConfig(
        mode="event_driven", formatter="w7_fmt", destinations=["d1"], debounce_seconds=60,
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    app = BridgeApp(_cfg(db, routes={"r1": route}), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        fp_r1 = app.scheduler._binding_fingerprint("r1", route)
        await app.state.buffer_event("r1", _ev("A"), binding_fingerprint=fp_r1)
        task = asyncio.create_task(
            app.scheduler._flush_buffer("r1", route, TriggerMode.EVENT_DRIVEN)
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        [row] = await app.state.list_delivery_outbox()
        assert row["status"] == "uncertain"
        # The buffered input was consumed with the outbox write: no silent re-flush/resend
        assert await app.state.count_buffered_events("r1") == 0
        res = await app.reconcile_delivery(row["delivery_id"], "mark_delivered")
        assert res["ok"] is True
        assert len(sink.calls) == 1
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-08: a Discord 2xx with an undecodable body is accepted and never reposted
# ---------------------------------------------------------------------------


class _Utf8Resp:
    status = 200
    headers: dict[str, str] = {}

    async def text(self) -> str:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    async def json(self) -> dict[str, Any]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    async def read(self) -> bytes:
        return b"\xff"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["webhook", "bot"])
async def test_w6_08_2xx_unicode_error_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    state = StateStore(tmp_path / f"w708_{kind}.db")
    await state.initialize()
    calls = 0

    @contextlib.asynccontextmanager
    async def _req(*a: Any, **k: Any):
        nonlocal calls
        calls += 1
        yield _Utf8Resp()

    module = "webhook" if kind == "webhook" else "app_sink"
    monkeypatch.setattr(f"edbridge.plugins.discord.{module}.safe_request", _req)
    try:
        async with aiohttp.ClientSession() as s:
            if kind == "webhook":
                sink: Any = DiscordWebhookSink(_discord_ctx(state), s)
                settings = {"webhook_url": "https://discord.com/api/webhooks/1/t", "max_retries": 3}
            else:
                sink = DiscordAppSink(_discord_ctx(state), s)
                settings = {"channel_id": "123456", "bot_token": "tok", "max_retries": 3}
            receipt = await sink.send(
                OutboundMessage(title="T", description="B"), destination_id="w", settings=settings
            )
        assert receipt.success is True
        assert receipt.disposition == "accepted"
        assert calls == 1
    finally:
        await state.close()


# ---------------------------------------------------------------------------
# EDB-W6-09: verified manual reconciliation resolves an uncertain explicit-key delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_09_manual_reconcile_resolves_uncertain(tmp_path: Path) -> None:
    db = tmp_path / "w709.db"
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        msg = OutboundMessage(title="T", description="x", idempotency_key="explicit-1")
        did, _ = await app.state.enqueue_delivery_retry_with_status(
            route_id="r1", destination_id="d1", message_dict=msg.model_dump(mode="json"),
            error="?", status_override="uncertain",
        )
        blind = await app.retry_delivery_now(did)
        assert blind["ok"] is False
        assert "reconcile" in blind["error"].lower()
        assert sink.calls == []

        res = await app.reconcile_delivery(did, "resend")
        assert res["ok"] is True
        assert sink.calls == [("d1", "x")]
        row = await app.state.get_delivery_outbox_item(did)
        assert row is not None and row["status"] == "delivered"

        # Resubmitting the same explicit key is deduplicated by the outbox
        again = await app.pipeline.deliver_single("d1", msg)
        assert again.success is True
        assert len(sink.calls) == 1
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_w6_09_mark_delivered_without_resend(tmp_path: Path) -> None:
    db = tmp_path / "w709b.db"
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        did, _ = await app.state.enqueue_delivery_retry_with_status(
            route_id="r1", destination_id="d1",
            message_dict=OutboundMessage(title="T", description="y").model_dump(mode="json"),
            error="?", status_override="uncertain",
        )
        res = await app.reconcile_delivery(did, "mark_delivered")
        assert res["ok"] is True
        assert sink.calls == []
        row = await app.state.get_delivery_outbox_item(did)
        assert row is not None and row["status"] == "delivered"
        bad = await app.reconcile_delivery(did, "resend")
        assert bad["ok"] is False
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_w6_09_reconcile_http_endpoint(tmp_path: Path) -> None:
    db = tmp_path / "w709c.db"
    sink = _Sink()
    cfg = _cfg(db, interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")))
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        did, _ = await app.state.enqueue_delivery_retry_with_status(
            route_id="r1", destination_id="d1",
            message_dict=OutboundMessage(title="T", description="z").model_dump(mode="json"),
            error="?", status_override="uncertain",
        )
        async with TestClient(TestServer(create_web_app(app))) as client:
            url = f"/api/v1/deliveries/{did}/reconcile"
            assert (await client.post(url, json={"action": "guess"})).status == 400
            missing = await client.post(
                "/api/v1/deliveries/nope/reconcile", json={"action": "resend"}
            )
            assert missing.status == 404
            ok = await client.post(url, json={"action": "resend"})
            assert ok.status == 200
            assert sink.calls == [("d1", "z")]
            again = await client.post(url, json={"action": "resend"})
            assert again.status == 409
            assert len(sink.calls) == 1
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# EDB-W6-10: a KeyError raised by reload after save restores runtime AND storage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w6_10_extension_reload_keyerror_restores_runtime_and_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    ensure_default_config(cfg_path, plugins=get_builtin_plugins())
    cfg = load_config(cfg_path)
    cfg.app.database_path = str(tmp_path / "ext.db")
    bridge = BridgeApp(
        cfg,
        plugins=get_builtin_plugins(),
        extensions=get_builtin_extensions(),
        config_path=cfg_path,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        before_text = cfg_path.read_text(encoding="utf-8")
        prev_cfg = bridge.config
        orig_reload = bridge.reload
        reloads: list[Any] = []

        async def _reload(new_cfg: Any) -> Any:
            reloads.append(new_cfg)
            if len(reloads) == 1:
                raise KeyError("plugin vanished during reload")
            return await orig_reload(new_cfg)

        monkeypatch.setattr(bridge, "reload", _reload)
        web_app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app)) as client:
            resp = await client.post(
                "/api/v1/extensions/gaming_servers_pack/apply",
                json={"inputs": {"discord_announcements_url": "https://discord.com/api/webhooks/1/t"}},
            )
            assert resp.status == 400
        assert len(reloads) == 2
        assert reloads[1] is prev_cfg
        assert cfg_path.read_text(encoding="utf-8") == before_text
        assert "discord_squad_hub" not in (bridge.config.destination_groups or {})

        # An unknown extension (nothing saved) is still a 404
        web_app2 = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app2)) as c2:
            missing = await c2.post("/api/v1/extensions/no_such_pack/apply", json={})
            assert missing.status == 404
    finally:
        await bridge.shutdown()


# ---------------------------------------------------------------------------
# Invariants 1-4
# ---------------------------------------------------------------------------


def test_invariant_1_only_the_sender_calls_sinks() -> None:
    pipeline_src = (SRC / "core" / "pipeline.py").read_text(encoding="utf-8")
    assert len(re.findall(r"\bsink\.send\(", pipeline_src)) == 1
    start = pipeline_src.index("async def send_claimed")
    end = pipeline_src.index("async def _record_failure")
    assert "sink.send(" in pipeline_src[start:end]
    # Scan EVERY Python module under src/edbridge/ — only Pipeline.send_claimed and the
    # documented out-of-process RPC transport endpoint (sdk/rpc_worker.py) may invoke sink.send.
    allowed_send_modules = {
        Path("core/pipeline.py"),
        Path("sdk/rpc_worker.py"),
    }
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel in allowed_send_modules:
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\bsink\.send\(", text), str(rel)
        assert not re.search(r"\.send\(\s*\n?\s*(msg|message)\b", text), str(rel)


@pytest.mark.asyncio
async def test_invariant_2_failed_outbox_write_consumes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = StateStore(tmp_path / "inv2.db")
    await state.initialize()
    try:
        rid = await state.buffer_event("r1", _ev("A"))
        orig_dismiss = state._dismiss_older_same_key_in_tx

        async def _boom(*a: Any, **k: Any) -> int:
            raise RuntimeError("fail mid-transaction")

        monkeypatch.setattr(state, "_dismiss_older_same_key_in_tx", _boom)
        with pytest.raises(RuntimeError):
            await state.enqueue_outbound(
                [{"destination_id": "d1", "message": _upd("x"), "route_id": "r1"}],
                consume_buffer=("r1", [rid]),
            )
        assert await state.count_buffered_events("r1") == 1
        assert await state.list_delivery_outbox() == []
        monkeypatch.setattr(state, "_dismiss_older_same_key_in_tx", orig_dismiss)
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_invariant_3_pending_updates_coalesce_to_one_row(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "inv3.db")
    await state.initialize()
    try:
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        for i in range(5):
            await state.enqueue_outbound(
                [{"destination_id": "d1", "message": _upd(f"v{i}"), "next_retry_at": future}]
            )
        pending = await state.list_delivery_outbox(statuses=["pending"])
        assert len(pending) == 1
        assert pending[0]["message"]["description"] == "v4"
    finally:
        await state.close()


@pytest.mark.asyncio
async def test_invariant_4_ambiguous_edit_retries_but_create_is_uncertain(tmp_path: Path) -> None:
    db = tmp_path / "inv4.db"

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        return DeliveryReceipt(
            destination_id=dest, success=False, error="reset", disposition="uncertain"
        )

    sink = _Sink(_h)
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        create = await app.pipeline.deliver_single(
            "d1", OutboundMessage.model_validate(_upd("c", uk="new-key"))
        )
        assert create.disposition == "uncertain"

        await app.state.set_posted_message("d1", "existing", "msg-1")
        edit = await app.pipeline.deliver_single(
            "d1", OutboundMessage.model_validate(_upd("e", uk="existing"))
        )
        assert edit.disposition != "uncertain"
        assert edit.delivery_id is not None
        row = await app.state.get_delivery_outbox_item(edit.delivery_id)
        assert row is not None and row["status"] == "pending"
    finally:
        await app.shutdown()
