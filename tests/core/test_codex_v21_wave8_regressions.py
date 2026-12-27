"""Wave 8 regression tests: closing all 11 Codex Astra Wave 7 findings (EDB-W7-01..11).

Each test maps to one of the 17 mandatory regression scenarios from the Codex Astra Wave 7
re-review and exercises the real outbox-first, single-sender delivery architecture.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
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
    RouteEntryConfig,
    RouteFilterConfig,
)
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
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.discord.app_sink import DiscordAppSink
from edbridge.plugins.discord.webhook import DiscordWebhookSink


class _PerEventFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [OutboundMessage(title="E", description=str(event.data.get("body")))]

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        return [OutboundMessage(title="E", description=str(e.data.get("body"))) for e in events]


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
    plugin_id = "w8"
    default_permissions = []

    def __init__(self, sink: _Sink | None = None) -> None:
        if sink is not None:
            _LAST_SINK[:] = [sink]
        self.sink = sink or _LAST_SINK[0]

    async def initialize(self, ctx: PluginContext) -> None:
        return None

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("w8.dest", self.sink)
        registry.register_formatter("w8_fmt", _PerEventFormatter())


def _cfg(
    db: Path,
    *,
    retry_enabled: bool = True,
    retry_max_attempts: int = 4,
    destinations: dict[str, DestinationEntryConfig] | None = None,
    **kw: Any,
) -> BridgeConfig:
    return BridgeConfig(
        app=AppSettings(
            database_path=str(db),
            delivery_retry_enabled=retry_enabled,
            delivery_retry_max_attempts=retry_max_attempts,
        ),
        destinations=(
            destinations
            if destinations is not None
            else {"d1": DestinationEntryConfig(plugin="w8.dest")}
        ),
        **kw,
    )


def _upd(body: str, *, uk: str = "k1", idem: str | None = None) -> OutboundMessage:
    return OutboundMessage(
        title="B",
        description=body,
        post_mode="update_or_create",
        update_key=uk,
        idempotency_key=idem,
    )


def _discord_ctx(state: StateStore) -> PluginContext:
    guard = PermissionGuard("discord", [Permission.STATE_READ, Permission.STATE_WRITE])
    return PluginContext(
        plugin_id="discord",
        guard=guard,
        bus=ScopedEventBus(guard, EventBus()),
        state=ScopedState(guard, state),
        timers=ScopedTimers(guard, TimerService()),
        settings={},
        logger=__import__("logging").getLogger("test.discord"),
    )


class _FakeResp:
    def __init__(
        self,
        status: int,
        body: dict[str, Any] | str | None = None,
        *,
        headers: dict[str, str] | None = None,
        fail_json: bool = False,
    ) -> None:
        self.status = status
        self.headers: dict[str, str] = headers or {}
        self._body = body
        self._fail_json = fail_json

    async def text(self) -> str:
        if isinstance(self._body, str):
            return self._body
        return json.dumps(self._body or {})

    async def json(self) -> dict[str, Any]:
        if self._fail_json:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        if isinstance(self._body, dict):
            return self._body
        return {}


# ---------------------------------------------------------------------------
# 1-3: EDB-W7-01 — Discord PATCH 404 -> fallback POST ambiguity & cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_patch_404_ambiguous_post_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w8_01_wh.db"
    ops: list[str] = []

    @contextlib.asynccontextmanager
    async def _req(session: Any, method: str, url: str, **kw: Any):
        ops.append(method)
        if method == "PATCH":
            yield _FakeResp(404, {"message": "Unknown Message"})
            return
        if len([m for m in ops if m == "POST"]) == 1:
            raise TimeoutError("lost response after fallback POST")
        yield _FakeResp(200, {"id": "msg-dup"})

    monkeypatch.setattr("edbridge.plugins.discord.webhook.safe_request", _req)
    async with aiohttp.ClientSession() as session:
        cfg = _cfg(
            db,
            destinations={
                "d1": DestinationEntryConfig(
                    plugin="w8.wh",
                    settings={
                        "webhook_url": "https://discord.com/api/webhooks/1/tok",
                        "max_retries": 0,
                    },
                )
            },
        )
        app = BridgeApp(cfg, plugins=[])
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            sink = DiscordWebhookSink(_discord_ctx(app.state), session)
            app.registry.register_sink("w8.wh", sink)
            await app.state.set_posted_message("d1", "board", "old-100")

            receipt = await app.pipeline.deliver_single("d1", _upd("hello", uk="board"))
            assert receipt.disposition == "uncertain"
            assert receipt.operation == "create"
            assert await app.state.get_posted_message("d1", "board") is None

            await app.process_delivery_retries(
                now_iso=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
            )
            assert ops == ["PATCH", "POST"]
            row = await app.state.get_delivery_outbox_item(receipt.delivery_id or "")
            assert row is not None and row["status"] == "uncertain"

            # Also verify: if clearing posted_messages fails on PATCH 404, never fall back to POST.
            ops.clear()
            await app.state.set_posted_message("d1", "board2", "old-200")

            async def _boom_del(*a: Any, **k: Any) -> None:
                raise RuntimeError("sqlite busy")

            monkeypatch.setattr(app.state, "delete_posted_message", _boom_del)
            r2 = await app.pipeline.deliver_single("d1", _upd("hello2", uk="board2"))
            assert r2.success is False
            assert r2.operation == "edit"
            assert ops == ["PATCH"]
        finally:
            await app.shutdown()


@pytest.mark.asyncio
async def test_bot_patch_404_ambiguous_post_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w8_01_bot.db"
    ops: list[str] = []

    @contextlib.asynccontextmanager
    async def _req(session: Any, method: str, url: str, **kw: Any):
        ops.append(method)
        if method == "PATCH":
            yield _FakeResp(404, {"message": "Unknown Message"})
            return
        if len([m for m in ops if m == "POST"]) == 1:
            raise TimeoutError("lost response after fallback POST")
        yield _FakeResp(200, {"id": "msg-dup"})

    monkeypatch.setattr("edbridge.plugins.discord.app_sink.safe_request", _req)
    async with aiohttp.ClientSession() as session:
        cfg = _cfg(
            db,
            destinations={
                "d1": DestinationEntryConfig(
                    plugin="w8.bot",
                    settings={
                        "channel_id": "123456",
                        "bot_token": "secret-bot-tok",
                        "max_retries": 0,
                    },
                )
            },
        )
        app = BridgeApp(cfg, plugins=[])
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            sink = DiscordAppSink(_discord_ctx(app.state), session)
            app.registry.register_sink("w8.bot", sink)
            await app.state.set_posted_message("d1", "board", "old-100")

            receipt = await app.pipeline.deliver_single("d1", _upd("hello", uk="board"))
            assert receipt.disposition == "uncertain"
            assert receipt.operation == "create"
            assert await app.state.get_posted_message("d1", "board") is None

            await app.process_delivery_retries(
                now_iso=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
            )
            assert ops == ["PATCH", "POST"]
            row = await app.state.get_delivery_outbox_item(receipt.delivery_id or "")
            assert row is not None and row["status"] == "uncertain"
        finally:
            await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["webhook", "bot"])
async def test_cancel_after_fallback_post_200_never_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str
) -> None:
    db = tmp_path / f"w8_01_cancel_{adapter}.db"
    ops: list[str] = []
    post_accepted = asyncio.Event()
    never_release = asyncio.Event()

    class _CancelAfter200Resp(_FakeResp):
        async def json(self) -> dict[str, Any]:
            post_accepted.set()
            await never_release.wait()
            return {"id": "msg-200"}

    @contextlib.asynccontextmanager
    async def _req(session: Any, method: str, url: str, **kw: Any):
        ops.append(method)
        if method == "PATCH":
            yield _FakeResp(404, {"message": "Unknown Message"})
            return
        yield _CancelAfter200Resp(200, {"id": "msg-200"})

    target_mod = (
        "edbridge.plugins.discord.webhook.safe_request"
        if adapter == "webhook"
        else "edbridge.plugins.discord.app_sink.safe_request"
    )
    monkeypatch.setattr(target_mod, _req)

    async with aiohttp.ClientSession() as session:
        dest_settings = (
            {"webhook_url": "https://discord.com/api/webhooks/1/tok", "max_retries": 0}
            if adapter == "webhook"
            else {"channel_id": "123456", "bot_token": "bot-tok", "max_retries": 0}
        )
        cfg = _cfg(
            db,
            destinations={
                "d1": DestinationEntryConfig(plugin=f"w8.{adapter}", settings=dest_settings)
            },
        )
        app = BridgeApp(cfg, plugins=[])
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            sink = (
                DiscordWebhookSink(_discord_ctx(app.state), session)
                if adapter == "webhook"
                else DiscordAppSink(_discord_ctx(app.state), session)
            )
            app.registry.register_sink(f"w8.{adapter}", sink)
            await app.state.set_posted_message("d1", "board", "old-100")

            task = asyncio.create_task(app.pipeline.deliver_single("d1", _upd("hello", uk="board")))
            await asyncio.wait_for(post_accepted.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            assert await app.state.get_posted_message("d1", "board") is None
            await app.process_delivery_retries(
                now_iso=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
            )
            assert ops == ["PATCH", "POST"]
            rows = await app.state.list_delivery_outbox(statuses=["uncertain", "pending"])
            assert len(rows) == 1
            assert rows[0]["status"] == "uncertain"
        finally:
            await app.shutdown()


# ---------------------------------------------------------------------------
# 4-5: EDB-W7-02 — Wave 5/6 upgrade migration reconciles accepted keys & revisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upgrade_wave6_accepted_key_suppresses_pending_retry(tmp_path: Path) -> None:
    db = tmp_path / "w8_02_key.db"
    now = datetime.now(UTC).isoformat()
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE delivery_outbox (
            delivery_id TEXT PRIMARY KEY,
            route_id TEXT NOT NULL,
            destination_id TEXT NOT NULL,
            message_json TEXT NOT NULL,
            events_json TEXT,
            update_key TEXT,
            revision INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 1,
            max_attempts INTEGER NOT NULL DEFAULT 4,
            next_retry_at TEXT,
            last_error TEXT,
            lease_owner TEXT,
            lease_generation INTEGER NOT NULL DEFAULT 0,
            lease_until TEXT,
            sending_started_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE delivery_idempotency (
            destination_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            owner_token TEXT NOT NULL,
            state TEXT NOT NULL,
            external_message_id TEXT,
            updated INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (destination_id, idempotency_key)
        );
        CREATE TABLE seen_events (
            owner_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (owner_id, event_id)
        );
        """
    )
    msg_k1 = OutboundMessage(title="T", description="once", idempotency_key="K1").model_dump(
        mode="json"
    )
    msg_k2 = OutboundMessage(title="T", description="dup", idempotency_key="K2").model_dump(
        mode="json"
    )
    # Pending row whose key K1 was already accepted in Wave 6 delivery_idempotency
    conn.execute(
        "INSERT INTO delivery_outbox (delivery_id, route_id, destination_id, message_json,"
        " status, attempts, max_attempts, next_retry_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("d-k1", "r1", "d1", json.dumps(msg_k1), "pending", 1, 4, past, past, past),
    )
    # Duplicate historical (d1, K2) rows to ensure migration resolves duplicates before unique index
    conn.execute(
        "INSERT INTO delivery_outbox (delivery_id, route_id, destination_id, message_json,"
        " status, attempts, max_attempts, next_retry_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("d-k2-a", "r1", "d1", json.dumps(msg_k2), "delivered", 1, 4, None, past, past),
    )
    conn.execute(
        "INSERT INTO delivery_outbox (delivery_id, route_id, destination_id, message_json,"
        " status, attempts, max_attempts, next_retry_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("d-k2-b", "r1", "d1", json.dumps(msg_k2), "pending", 1, 4, past, now, now),
    )
    conn.execute(
        "INSERT INTO delivery_idempotency VALUES (?,?,?,?,?,?,?,?,?)",
        ("d1", "K1", "tok", "accepted", "m1", 0, None, now, now),
    )
    conn.execute(
        "INSERT INTO seen_events VALUES (?,?,?)",
        ("idempotency:d1", "K3", now),
    )
    conn.commit()
    conn.close()

    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        await app.process_delivery_retries()
        assert sink.calls == []

        row_k1 = await app.state.get_delivery_outbox_item("d-k1")
        assert row_k1 is not None and row_k1["status"] == "delivered"

        # Replaying K1, K2, or K3 (from seen_events) must also be suppressed.
        r1 = await app.pipeline.deliver_single(
            "d1", OutboundMessage(title="T", description="once", idempotency_key="K1")
        )
        r2 = await app.pipeline.deliver_single(
            "d1", OutboundMessage(title="T", description="dup", idempotency_key="K2")
        )
        r3 = await app.pipeline.deliver_single(
            "d1", OutboundMessage(title="T", description="seen", idempotency_key="K3")
        )
        assert r1.success is True and r2.success is True and r3.success is True
        assert sink.calls == []
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_upgrade_wave6_accepted_revision_suppresses_old_dead_letter(tmp_path: Path) -> None:
    db = tmp_path / "w8_02_rev.db"
    now = datetime.now(UTC).isoformat()
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE delivery_outbox (
            delivery_id TEXT PRIMARY KEY,
            route_id TEXT NOT NULL,
            destination_id TEXT NOT NULL,
            message_json TEXT NOT NULL,
            events_json TEXT,
            update_key TEXT,
            revision INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 4,
            max_attempts INTEGER NOT NULL DEFAULT 4,
            next_retry_at TEXT,
            last_error TEXT,
            lease_owner TEXT,
            lease_generation INTEGER NOT NULL DEFAULT 0,
            lease_until TEXT,
            sending_started_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE delivery_revisions (
            destination_id TEXT NOT NULL,
            update_key TEXT NOT NULL,
            next_revision INTEGER NOT NULL DEFAULT 0,
            accepted_revision INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (destination_id, update_key)
        );
        """
    )
    old_msg = _upd("old-rev-1", uk="board").model_dump(mode="json")
    conn.execute(
        "INSERT INTO delivery_outbox (delivery_id, route_id, destination_id, message_json,"
        " update_key, revision, status, attempts, max_attempts, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("d-rev1", "r1", "d1", json.dumps(old_msg), "board", 1, "dead_letter", 4, 4, past, past),
    )
    conn.execute(
        "INSERT INTO delivery_revisions VALUES (?,?,?,?,?)",
        ("d1", "board", 2, 2, now),
    )
    conn.commit()
    conn.close()

    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        old_row = await app.state.get_delivery_outbox_item("d-rev1")
        assert old_row is not None and old_row["status"] == "dismissed"

        retry_res = await app.retry_delivery_now("d-rev1")
        assert retry_res["receipt"] is None
        assert sink.calls == []

        # Enqueue a brand-new Wave 8 pending row for the same update_key (which has revision=0)
        # and restart the app: one-time migration must NOT dismiss new Wave 8 rows!
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        [(new_did, _)] = await app.state.enqueue_outbound(
            [
                {
                    "destination_id": "d1",
                    "message": _upd("fresh-w8", uk="board").model_dump(mode="json"),
                    "next_retry_at": future,
                }
            ]
        )
    finally:
        await app.shutdown()

    sink2 = _Sink()
    app2 = BridgeApp(_cfg(db), plugins=[_Plugin(sink2)])
    await app2.startup(start_sources=False, start_interfaces=False)
    try:
        fresh_row = await app2.state.get_delivery_outbox_item(new_did or "")
        assert fresh_row is not None and fresh_row["status"] == "pending"
    finally:
        await app2.shutdown()


# ---------------------------------------------------------------------------
# 6: EDB-W7-03 — Atomic buffer consumption across reload & partial overlap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_flush_across_reload_consumes_input_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w8_03.db"
    sink = _Sink()
    route = RouteEntryConfig(
        mode="event_driven",
        formatter="w8_fmt",
        destinations=["d1"],
        debounce_seconds=60,
        filters=RouteFilterConfig(event_types=["t.*"]),
    )
    cfg = _cfg(db, routes={"r1": route})
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        ev_a = InternalEvent(source_id="s", event_type="t.x", data={"body": "A"}).model_dump_json()
        fp_r1 = app.scheduler._binding_fingerprint("r1", route)
        await app.state.buffer_event("r1", ev_a, binding_fingerprint=fp_r1)

        paused = asyncio.Event()
        resume = asyncio.Event()
        orig_exec = app.pipeline.execute

        async def _pause_once(*a: Any, **k: Any) -> Any:
            paused.set()
            await resume.wait()
            return await orig_exec(*a, **k)

        monkeypatch.setattr(app.pipeline, "execute", _pause_once)
        t1 = asyncio.create_task(app.scheduler._flush_buffer("r1", route, TriggerMode.MANUAL))
        await asyncio.wait_for(paused.wait(), timeout=2.0)

        await app.reload(cfg)
        r2 = await app.scheduler._flush_buffer("r1", route, TriggerMode.MANUAL)
        assert r2.status == "ok"

        resume.set()
        r1 = await t1
        assert r1.status == "skipped"
        assert r1.buffer_already_consumed is True
        assert sink.calls == [("d1", "A")]

        # Partial overlap: flush peeks [id_b, id_c], id_b is consumed externally before commit.
        # Flush must roll back and leave id_c intact in buffered_events (not delete it!).
        sink.calls.clear()
        fp_r1_after = app.scheduler._binding_fingerprint("r1", route)
        id_b = await app.state.buffer_event(
            "r1",
            InternalEvent(source_id="s", event_type="t.x", data={"body": "B"}).model_dump_json(),
            binding_fingerprint=fp_r1_after,
        )
        await app.state.buffer_event(
            "r1",
            InternalEvent(source_id="s", event_type="t.x", data={"body": "C"}).model_dump_json(),
            binding_fingerprint=fp_r1_after,
        )
        paused2 = asyncio.Event()
        resume2 = asyncio.Event()
        orig_exec2 = app.pipeline.execute

        async def _pause_partial(*a: Any, **k: Any) -> Any:
            paused2.set()
            await resume2.wait()
            return await orig_exec2(*a, **k)

        monkeypatch.setattr(app.pipeline, "execute", _pause_partial)
        t_partial = asyncio.create_task(
            app.scheduler._flush_buffer("r1", route, TriggerMode.MANUAL)
        )
        await asyncio.wait_for(paused2.wait(), timeout=2.0)
        await app.state.delete_buffered_event_ids("r1", [id_b])
        resume2.set()
        r_partial = await t_partial
        assert r_partial.status == "skipped"
        assert r_partial.buffer_already_consumed is True
        assert sink.calls == []
        assert await app.state.count_buffered_events("r1") == 1
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 7-8: EDB-W7-04 — Studio destination test & processing dismissal exclusivity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_studio_destination_test_respects_active_update(tmp_path: Path) -> None:
    db = tmp_path / "w8_04a.db"
    entered = asyncio.Event()
    release = asyncio.Event()
    concurrent = 0
    max_concurrent = 0

    async def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        try:
            if msg.description == "A":
                entered.set()
                await release.wait()
            return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")
        finally:
            concurrent -= 1

    sink = _Sink(_h)
    cfg = _cfg(db, interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")))
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        t1 = asyncio.create_task(app.pipeline.deliver_single("d1", _upd("A", uk="k1")))
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        async with TestClient(TestServer(create_web_app(app))) as client:
            resp = await client.post(
                "/api/v1/destinations/d1/test",
                json={"message": _upd("B", uk="k1").model_dump(mode="json")},
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["disposition"] == "retry_queued"
            assert body["delivery_id"]

        release.set()
        await t1
        assert max_concurrent == 1

        summary = await app.process_delivery_retries()
        assert summary["delivered"] == 1
        assert [c[1] for c in sink.calls] == ["A", "B"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_processing_delivery_cannot_be_dismissed(tmp_path: Path) -> None:
    db = tmp_path / "w8_04b.db"
    entered = asyncio.Event()
    release = asyncio.Event()
    concurrent = 0
    max_concurrent = 0

    async def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        nonlocal concurrent, max_concurrent
        concurrent += 1
        max_concurrent = max(max_concurrent, concurrent)
        try:
            if msg.description == "A":
                entered.set()
                await release.wait()
            return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")
        finally:
            concurrent -= 1

    sink = _Sink(_h)
    cfg = _cfg(db, interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")))
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        t1 = asyncio.create_task(app.pipeline.deliver_single("d1", _upd("A", uk="k1")))
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        processing = await app.state.list_delivery_outbox(statuses=["processing"])
        assert len(processing) == 1
        did_a = processing[0]["delivery_id"]

        assert await app.dismiss_delivery(did_a) is False
        async with TestClient(TestServer(create_web_app(app))) as client:
            resp = await client.delete(f"/api/v1/deliveries/{did_a}")
            assert resp.status == 409

        # Enqueue B while A is still in flight; B must stay queued, not run concurrently!
        r_b = await app.pipeline.deliver_single("d1", _upd("B", uk="k1"))
        assert r_b.disposition == "retry_queued"
        assert max_concurrent == 1

        release.set()
        await t1
        summary = await app.process_delivery_retries()
        assert summary["delivered"] == 1
        assert max_concurrent == 1
        assert [c[1] for c in sink.calls] == ["A", "B"]
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 9-10: EDB-W7-05 — Strict monotonic sequence ordering & reconcile supersession
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_old_update_cannot_replace_newer_delivery(tmp_path: Path) -> None:
    db = tmp_path / "w8_05_rec.db"
    first = True

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        nonlocal first
        if first:
            first = False
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="ambiguous",
                disposition="uncertain",
                operation="create",
            )
        return DeliveryReceipt(
            destination_id=dest, success=True, disposition="accepted", operation="create"
        )

    sink = _Sink(_h)
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        r_old = await app.pipeline.deliver_single("d1", _upd("old", uk="k1"))
        assert r_old.disposition == "uncertain" and r_old.delivery_id

        r_new = await app.pipeline.deliver_single("d1", _upd("new", uk="k1"))
        assert r_new.success is True

        # Even aggressive finished-row pruning must retain the superseding delivered row
        # while the older uncertain row still exists for the same update_key!
        await app.state.purge_finished_deliveries(keep_recent=0)

        res = await app.reconcile_delivery(r_old.delivery_id, "resend")
        assert res["ok"] is True
        assert res["outcome"] == "superseded"
        assert res["superseded"] is True
        assert res["item"] is not None and res["item"]["status"] == "dismissed"
        assert [c[1] for c in sink.calls] == ["old", "new"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_equal_timestamp_updates_preserve_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w8_05_ts.db"
    fixed_ts = "2026-12-22T12:00:00+00:00"
    monkeypatch.setattr("edbridge.core.state._iso_now", lambda: fixed_ts)

    first = True

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        nonlocal first
        if first:
            first = False
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="ambiguous",
                disposition="uncertain",
                operation="create",
            )
        return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")

    sink = _Sink(_h)
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        r_old = await app.pipeline.deliver_single("d1", _upd("v1", uk="same-ts"))
        assert r_old.disposition == "uncertain" and r_old.delivery_id

        r_new = await app.pipeline.deliver_single("d1", _upd("v2", uk="same-ts"))
        assert r_new.success is True

        old_item = await app.state.get_delivery_outbox_item(r_old.delivery_id)
        new_item = await app.state.get_delivery_outbox_item(r_new.delivery_id or "")
        assert old_item is not None and new_item is not None
        assert old_item["created_at"] == new_item["created_at"] == fixed_ts
        assert int(new_item["seq"]) > int(old_item["seq"])

        res = await app.reconcile_delivery(r_old.delivery_id, "resend")
        assert res["outcome"] == "superseded"
        assert [c[1] for c in sink.calls] == ["v1", "v2"]
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 11: EDB-W7-06 — In-flight 429 transfers Retry-After deadline to newer pending
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inflight_429_transfers_deadline_to_newer_pending_update(tmp_path: Path) -> None:
    db = tmp_path / "w8_06.db"
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        if msg.description == "A":
            entered.set()
            await release.wait()
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="HTTP 429 Too Many Requests",
                retry_after_seconds=600.0,
            )
        return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")

    sink = _Sink(_h)
    # Also test with max_attempts=1 (so A would dead-letter without next_retry_at) to prove
    # rate_limit_until still transfers cleanly!
    app = BridgeApp(_cfg(db, retry_max_attempts=1), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        t1 = asyncio.create_task(app.pipeline.deliver_single("d1", _upd("A", uk="k1")))
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        r_b = await app.pipeline.deliver_single("d1", _upd("B", uk="k1"))
        assert r_b.disposition == "retry_queued" and r_b.delivery_id

        release.set()
        await t1

        # Immediate drain must NOT bypass the 600s Retry-After window!
        s_now = await app.process_delivery_retries()
        assert s_now["delivered"] == 0
        assert [c[1] for c in sink.calls] == ["A"]

        # Once the 600s window expires, B delivers cleanly.
        s_later = await app.process_delivery_retries(
            now_iso=(datetime.now(UTC) + timedelta(seconds=605)).isoformat()
        )
        assert s_later["delivered"] == 1
        assert [c[1] for c in sink.calls] == ["A", "B"]
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 12-13: EDB-W7-07 — Durable idempotency across pruning & update coalescing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finished_history_pruning_preserves_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "w8_07_prune.db"
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        msg = OutboundMessage(title="T", description="orig", idempotency_key="K-persist")
        r1 = await app.pipeline.deliver_single("d1", msg)
        assert r1.success is True and r1.delivery_id

        for i in range(110):
            await app.pipeline.deliver_single("d1", OutboundMessage(title="T", description=f"u{i}"))

        purged = await app.state.purge_finished_deliveries(keep_recent=50)
        assert purged > 0
        assert await app.state.get_delivery_outbox_item(r1.delivery_id) is None

        before = len(sink.calls)
        r_dup = await app.pipeline.deliver_single("d1", msg)
        assert r_dup.success is True
        assert r_dup.disposition == "accepted"
        assert len(sink.calls) == before
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_coalesced_idempotency_matches_current_payload(tmp_path: Path) -> None:
    db = tmp_path / "w8_07_coalesce.db"
    sink = _Sink()
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        await app.state.enqueue_outbound(
            [
                {
                    "destination_id": "d1",
                    "message": _upd("A", uk="k1", idem="KA").model_dump(mode="json"),
                    "next_retry_at": future,
                }
            ]
        )
        # Coalesce newer payload B with key KB onto the pending row
        await app.state.enqueue_outbound(
            [
                {
                    "destination_id": "d1",
                    "message": _upd("B", uk="k1", idem="KB").model_dump(mode="json"),
                    "next_retry_at": future,
                }
            ]
        )
        # Dispatch coalesced row -> delivers B
        s = await app.process_delivery_retries(
            now_iso=(datetime.now(UTC) + timedelta(hours=2)).isoformat()
        )
        assert s["delivered"] == 1
        assert [c[1] for c in sink.calls] == ["B"]

        # Replaying KB must be suppressed as accepted (0 extra sends)
        r_kb = await app.pipeline.deliver_single("d1", _upd("B", uk="k1", idem="KB"))
        assert r_kb.success is True and r_kb.disposition == "accepted"

        # Replaying superseded KA must be suppressed as superseded (never overwrites B!)
        r_ka = await app.pipeline.deliver_single("d1", _upd("A", uk="k1", idem="KA"))
        assert r_ka.success is True and r_ka.superseded is True
        assert [c[1] for c in sink.calls] == ["B"]
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 14: EDB-W7-08 — Retries disabled still dispatches queued first attempts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retries_disabled_still_dispatches_queued_first_attempt(tmp_path: Path) -> None:
    db = tmp_path / "w8_08.db"
    entered = asyncio.Event()
    release = asyncio.Event()
    b_delivered = asyncio.Event()

    async def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        if msg.description == "A":
            entered.set()
            await release.wait()
        elif msg.description == "B":
            b_delivered.set()
        elif msg.description == "fail-once":
            return DeliveryReceipt(destination_id=dest, success=False, error="500")
        return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")

    sink = _Sink(_h)
    app = BridgeApp(_cfg(db, retry_enabled=False), plugins=[_Plugin(sink)])
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        # Outbox dispatcher timer is active even when automatic retries are disabled.
        assert len(app.timers.list_timers(owner_id="core.delivery")) == 1

        t1 = asyncio.create_task(app.pipeline.deliver_single("d1", _upd("A", uk="k1")))
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        r_b = await app.pipeline.deliver_single("d1", _upd("B", uk="k1"))
        assert r_b.disposition == "retry_queued"

        release.set()
        await t1
        # Wake-up dispatcher automatically dispatches queued first attempt B!
        await asyncio.wait_for(b_delivered.wait(), timeout=2.0)
        assert [c[1] for c in sink.calls] == ["A", "B"]

        # Meanwhile, a pre-existing retry row (attempts >= 1) is NOT auto-retried when disabled.
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        [(retry_did, _)] = await app.state.enqueue_outbound(
            [
                {
                    "destination_id": "d1",
                    "message": OutboundMessage(title="R", description="retry-me").model_dump(
                        mode="json"
                    ),
                    "attempts": 1,
                    "max_attempts": 4,
                    "next_retry_at": past,
                }
            ]
        )
        summary = await app.process_delivery_retries()
        assert summary["processed"] == 0
        row = await app.state.get_delivery_outbox_item(retry_did or "")
        assert row is not None and row["status"] == "pending" and row["attempts"] == 1
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 15: EDB-W7-09 — Reconcile reports truthful outcome (API & BridgeApp)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_remaining_uncertain_reports_truthful_outcome(tmp_path: Path) -> None:
    db = tmp_path / "w8_09.db"
    mode = {"behavior": "uncertain"}

    def _h(dest: str, msg: OutboundMessage) -> DeliveryReceipt:
        if mode["behavior"] == "uncertain":
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="connection reset",
                disposition="uncertain",
                operation="create",
            )
        if mode["behavior"] == "fail":
            return DeliveryReceipt(
                destination_id=dest,
                success=False,
                error="503 unavailable",
                disposition="unresolved",
                operation="create",
            )
        return DeliveryReceipt(destination_id=dest, success=True, disposition="accepted")

    sink = _Sink(_h)
    cfg = _cfg(db, interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")))
    app = BridgeApp(cfg, plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        r1 = await app.pipeline.deliver_single("d1", OutboundMessage(title="T", description="u1"))
        assert r1.disposition == "uncertain" and r1.delivery_id

        async with TestClient(TestServer(create_web_app(app))) as client:
            # Resend remains uncertain -> HTTP 200 with ok=False, outcome="uncertain"
            resp = await client.post(
                f"/api/v1/deliveries/{r1.delivery_id}/reconcile",
                json={"action": "resend"},
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["ok"] is False
            assert body["outcome"] == "uncertain"
            assert body["error"]
            assert body["item"]["status"] == "uncertain"

            # Resend fails with retryable error -> ok=False, outcome="retry_queued"
            mode["behavior"] = "fail"
            resp2 = await client.post(
                f"/api/v1/deliveries/{r1.delivery_id}/reconcile",
                json={"action": "resend"},
            )
            assert resp2.status == 200
            body2 = await resp2.json()
            assert body2["ok"] is False
            assert body2["outcome"] == "retry_queued"
            assert body2["error"]

            # Reconciling a row that is no longer 'uncertain' returns HTTP 409 conflict
            resp3 = await client.post(
                f"/api/v1/deliveries/{r1.delivery_id}/reconcile",
                json={"action": "mark_delivered"},
            )
            assert resp3.status == 409
            body3 = await resp3.json()
            assert body3["conflict"] is True
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 16: EDB-W7-10 — Failed retry finalization never claims durable retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_retry_finalization_does_not_claim_durable_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "w8_10.db"
    sink = _Sink(lambda d, m: DeliveryReceipt(destination_id=d, success=False, error="503"))
    app = BridgeApp(_cfg(db), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Case A: persistence exception during mark_delivery_retry_failed
        async def _boom(*a: Any, **k: Any) -> bool:
            raise RuntimeError("database is locked")

        orig = app.state.mark_delivery_retry_failed
        monkeypatch.setattr(app.state, "mark_delivery_retry_failed", _boom)
        r_exc = await app.pipeline.deliver_single("d1", OutboundMessage(title="T", description="a"))
        assert r_exc.success is False
        assert r_exc.disposition == "unresolved"

        # Case B: lost lease (0-row fenced update returns False)
        async def _lost_lease(*a: Any, **k: Any) -> bool:
            return False

        monkeypatch.setattr(app.state, "mark_delivery_retry_failed", _lost_lease)
        r_lost = await app.pipeline.deliver_single(
            "d1", OutboundMessage(title="T", description="b")
        )
        assert r_lost.success is False
        assert r_lost.disposition == "unresolved"
        monkeypatch.setattr(app.state, "mark_delivery_retry_failed", orig)
    finally:
        await app.shutdown()


# ---------------------------------------------------------------------------
# 17: EDB-W7-11 — Coalesced replacement payload gets a fresh attempt budget
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replacement_payload_has_defined_attempt_budget(tmp_path: Path) -> None:
    db = tmp_path / "w8_11.db"
    sink = _Sink(lambda d, m: DeliveryReceipt(destination_id=d, success=False, error="500"))
    app = BridgeApp(_cfg(db, retry_max_attempts=4), plugins=[_Plugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        [(did, _)] = await app.state.enqueue_outbound(
            [
                {
                    "destination_id": "d1",
                    "message": _upd("stale", uk="k1").model_dump(mode="json"),
                    "attempts": 3,
                    "max_attempts": 4,
                    "next_retry_at": future,
                    "error": "previous failure",
                }
            ]
        )
        assert did is not None

        # Coalesce a fresh replacement update onto the pending row
        r_new = await app.pipeline.deliver_single("d1", _upd("fresh", uk="k1"))
        assert r_new.disposition == "retry_queued"
        item = await app.state.get_delivery_outbox_item(did)
        assert item is not None
        assert item["message"]["description"] == "fresh"
        assert item["attempts"] == 0
        assert item["max_attempts"] == 4
        assert item["last_error"] is None
        # Later rate-limit/backoff window from the replaced row is preserved
        assert item["next_retry_at"] == future

        # First failure of the replacement payload increments to 1/4 (stays pending)
        s = await app.process_delivery_retries(
            limit=1,
            now_iso=(datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        )
        assert s["rescheduled"] == 1
        assert s["dead_lettered"] == 0
        item_after = await app.state.get_delivery_outbox_item(did)
        assert item_after is not None
        assert item_after["status"] == "pending"
        assert item_after["attempts"] == 1
    finally:
        await app.shutdown()
