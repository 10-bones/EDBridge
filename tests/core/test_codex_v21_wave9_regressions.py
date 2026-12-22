"""Release regressions for upgrades, rate limits and durable delivery outcomes."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from edbridge.core.app import BridgeApp
from edbridge.core.config import AppSettings, BridgeConfig, DestinationEntryConfig
from edbridge.core.events import DeliveryReceipt, OutboundMessage
from edbridge.core.state import StateStore

PAST = "2000-01-01T00:00:00+00:00"


def _update(title: str, key: str | None = None) -> OutboundMessage:
    return OutboundMessage(
        title=title, update_key="board", post_mode="update_or_create", idempotency_key=key
    )


@asynccontextmanager
async def _bridge(path: Path, sink: AsyncMock) -> AsyncIterator[BridgeApp]:
    app = BridgeApp(
        BridgeConfig(
            app=AppSettings(database_path=str(path)),
            destinations={"out": DestinationEntryConfig(plugin="fixture")},
        ),
        discover_entrypoints=False,
    )
    app.registry.sinks["fixture"] = sink
    try:
        await app.state.initialize()
        yield app
    finally:
        await app.state.close()


async def _historical_db(path: Path) -> None:
    # Retain the unique index installed by Wave 7. Only the migration markers
    # are removed so this fixture can reproduce the staged upgrade.
    store = StateStore(path)
    await store.initialize()
    await store.close()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM schema_migrations")


def _insert(
    conn: sqlite3.Connection,
    did: str,
    message: OutboundMessage,
    status: str,
    stored_key: str | None,
    revision: int = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO delivery_outbox (
            delivery_id, route_id, destination_id, message_json, update_key, status,
            idempotency_key, next_retry_at, created_at, updated_at, revision
        ) VALUES (?, 'route', 'out', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            did,
            message.model_dump_json(),
            message.update_key,
            status,
            stored_key,
            PAST if status == "pending" else None,
            PAST,
            PAST,
            revision,
        ),
    )


async def test_staged_upgrade_reassigns_key_before_retry(tmp_path: Path) -> None:
    path = tmp_path / "staged.db"
    await _historical_db(path)
    msg = OutboundMessage(title="report", idempotency_key="K")
    with closing(sqlite3.connect(path)) as conn, conn:
        _insert(conn, "wave6", msg, "pending", None)
        _insert(conn, "wave7", msg, "dead_letter", "K")

    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    for _ in range(2):
        async with _bridge(path, sink) as app:
            canonical = await app.state.get_delivery_outbox_item("wave6")
            duplicate = await app.state.get_delivery_outbox_item("wave7")
            assert canonical and canonical["idempotency_key"] == "K"
            assert duplicate and duplicate["status"] == "dismissed"
            assert duplicate["idempotency_key"] is None
            await app.process_delivery_retries()
    sink.send.assert_awaited_once()


@pytest.mark.parametrize("wave8", [False, True])
async def test_repair_coalesced_payload_identity(tmp_path: Path, wave8: bool) -> None:
    path = tmp_path / "coalesced.db"
    await _historical_db(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        _insert(conn, "report", _update("B", "KB"), "delivered", "KA")
        if wave8:
            conn.execute(
                "INSERT INTO schema_migrations VALUES ('wave7_legacy_reconcile', ?)", (PAST,)
            )
            conn.execute(
                "INSERT INTO accepted_idempotency_keys VALUES ('out', 'KA', 'report',"
                " 'delivered', ?)",
                (PAST,),
            )
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    async with _bridge(path, sink) as app:
        r = await app.state.get_delivery_outbox_item("report")
        assert r and r["idempotency_key"] == "KB"
        await app.state.purge_finished_deliveries(keep_recent=0)
    async with _bridge(path, sink) as app:
        a = await app.pipeline.deliver_single("out", _update("A", "KA"))
        b = await app.pipeline.deliver_single("out", _update("B", "KB"))
        assert a.superseded and b.success and not b.superseded
        sink.send.assert_not_awaited()


async def test_inherited_processing_waits_for_expiry_then_honors_accepted_revision(
    tmp_path: Path,
) -> None:
    path = tmp_path / "claim.db"
    await _historical_db(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        _insert(conn, "old", _update("old", "K"), "processing", "K", revision=1)
        conn.execute(
            "CREATE TABLE delivery_revisions(destination_id, update_key, accepted_revision)"
        )
        conn.execute("INSERT INTO delivery_revisions VALUES ('out', 'board', 2)")
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    async with _bridge(path, sink) as app:
        await app.state.set_posted_message("out", "board", "external-id")
        await app.state.recover_stale_processing_deliveries(active_delivery_ids={"old"})
        r = await app.state.get_delivery_outbox_item("old")
        assert r and r["status"] == "processing"
        await app.process_delivery_retries()
        r = await app.state.get_delivery_outbox_item("old")
        assert r and r["status"] == "dismissed"
        await app.state.purge_finished_deliveries(keep_recent=0)
        assert (await app.pipeline.deliver_single("out", _update("old", "K"))).superseded
        sink.send.assert_not_awaited()


async def test_terminal_rate_limit_survives_pruning_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "rate.db"
    sink = AsyncMock()
    sink.send.side_effect = [
        DeliveryReceipt(destination_id="out", success=False, error="429", retry_after_seconds=600),
        DeliveryReceipt(destination_id="out", success=True),
    ]
    start = datetime.now(UTC)
    async with _bridge(path, sink) as app:
        a = await app.pipeline.deliver_single("out", _update("A"), max_attempts=1)
        assert a.disposition == "dead_lettered"
        assert await app.dismiss_delivery(a.delivery_id)
        await app.state.purge_finished_deliveries(keep_recent=0)

    async with _bridge(path, sink) as app:
        b = await app.pipeline.deliver_single("out", _update("B"))
        assert b.disposition == "retry_queued"
        item = await app.state.get_delivery_outbox_item(b.delivery_id)
        assert item and datetime.fromisoformat(item["next_retry_at"]) >= start + timedelta(
            seconds=600
        )
        assert not (await app.retry_delivery_now(b.delivery_id))["ok"]
        await app.process_delivery_retries(now_iso=(start + timedelta(seconds=599)).isoformat())
        sink.send.assert_awaited_once()
        await app.process_delivery_retries(now_iso=(start + timedelta(seconds=610)).isoformat())
        assert [c.args[0].title for c in sink.send.await_args_list] == ["A", "B"]


async def test_dismissed_uncertain_create_stays_suppressed(tmp_path: Path) -> None:
    path = tmp_path / "dismiss.db"
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(
        destination_id="out", success=False, disposition="uncertain", operation="create"
    )
    msg = OutboundMessage(title="original", idempotency_key="K")
    async with _bridge(path, sink) as app:
        original = await app.pipeline.deliver_single("out", msg)
        assert original.disposition == "uncertain"
        assert await app.dismiss_delivery(original.delivery_id)
        await app.state.purge_finished_deliveries(keep_recent=0)
        await app.state.prune_old_records()
    async with _bridge(path, sink) as app:
        assert (await app.pipeline.deliver_single("out", msg)).superseded
        sink.send.assert_awaited_once()


@pytest.mark.parametrize("budget", [1, 4])
async def test_superseded_failure_reports_actual_transition(tmp_path: Path, budget: int) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def fail(*args, **kwargs):
        entered.set()
        await release.wait()
        return DeliveryReceipt(
            destination_id="out", success=False, error="429", retry_after_seconds=60
        )

    sink = AsyncMock()
    sink.send.side_effect = fail
    async with _bridge(tmp_path / "overlap.db", sink) as app:
        task = asyncio.create_task(
            app.pipeline.deliver_single("out", _update("A"), max_attempts=budget)
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            b = await app.pipeline.deliver_single("out", _update("B"))
        finally:
            release.set()
            a = await task
        r = await app.state.get_delivery_outbox_item(a.delivery_id)
        assert r and r["status"] == "dismissed"
        assert a.superseded and a.disposition == "accepted"
        assert b.disposition == "retry_queued"
        sink.send.assert_awaited_once()
