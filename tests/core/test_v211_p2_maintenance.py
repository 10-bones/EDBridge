"""Regression tests for v2.1.1 P2 maintenance items (EDB-W8-06, 07, 08, 10, 11)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from aiohttp.test_utils import TestClient, TestServer

from edbridge.ai.orchestrator import AiOrchestrator
from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
)
from edbridge.core.events import DeliveryReceipt, OutboundMessage
from edbridge.core.permissions import Permission, PermissionGuard, PluginContext, ScopedState
from edbridge.core.state import StateStore
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.discord.app_sink import DiscordAppSink
from edbridge.plugins.discord.webhook import DiscordWebhookSink

PAST = "2000-01-01T00:00:00+00:00"


def _update(title: str, key: str | None = None) -> OutboundMessage:
    return OutboundMessage(
        title=title, update_key="board", post_mode="update_or_create", idempotency_key=key
    )


@asynccontextmanager
async def _bridge(
    path: Path,
    sink: AsyncMock,
    *,
    retry_enabled: bool = True,
) -> AsyncIterator[BridgeApp]:
    app = BridgeApp(
        BridgeConfig(
            app=AppSettings(
                database_path=str(path),
                delivery_retry_enabled=retry_enabled,
            ),
            destinations={"out": DestinationEntryConfig(plugin="fixture")},
            routes={
                "r1": RouteEntryConfig(
                    formatter="generic",
                    destinations=["out"],
                )
            },
        ),
        discover_entrypoints=False,
    )
    app.registry.sinks["fixture"] = sink
    try:
        await app.state.initialize()
        yield app
    finally:
        await app.state.close()


# --- EDB-W8-06: Optional verified external_message_id on mark_delivered ---


async def test_reconcile_mark_delivered_binds_optional_external_message_id(tmp_path: Path) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(
        destination_id="out", success=False, disposition="uncertain", operation="create"
    )
    async with _bridge(tmp_path / "reconcile_bind.db", sink) as app:
        first = await app.pipeline.deliver_single("out", _update("Initial", "k1"))
        assert first.disposition == "uncertain" and first.delivery_id
        assert await app.state.get_posted_message("out", "board") is None

        res = await app.reconcile_delivery(
            first.delivery_id,
            "mark_delivered",
            external_message_id="  1234567890  ",
        )
        assert res["ok"] is True
        assert res["outcome"] == "delivered"
        assert res["external_message_id"] == "1234567890"
        assert res["external_message_id_bound"] is True
        assert await app.state.get_posted_message("out", "board") == "1234567890"

        # Passing external_message_id with resend must be rejected.
        with pytest.raises(ValueError, match="mark_delivered"):
            await app.reconcile_delivery(
                first.delivery_id,
                "resend",
                external_message_id="999",
            )


@pytest.mark.parametrize(
    "bad_id",
    [
        "../other",
        "123/456",
        "123?wait=true",
        "123#frag",
        "bad id with space",
        ".",
        "..",
        "x" * 129,
    ],
)
async def test_reconcile_rejects_malformed_external_message_id(
    tmp_path: Path, bad_id: str
) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(
        destination_id="out", success=False, disposition="uncertain", operation="create"
    )
    async with _bridge(tmp_path / "bad_ext_id.db", sink) as app:
        first = await app.pipeline.deliver_single("out", _update("Card", "k-bad"))
        assert first.delivery_id
        with pytest.raises(ValueError, match="external_message_id"):
            await app.reconcile_delivery(
                first.delivery_id, "mark_delivered", external_message_id=bad_id
            )
        web_app = create_web_app(app, api_token="secret-admin-token", ui_enabled=False)
        headers = {"Authorization": "Bearer secret-admin-token"}
        async with TestClient(TestServer(web_app)) as client:
            resp = await client.post(
                f"/api/v1/deliveries/{first.delivery_id}/reconcile",
                headers=headers,
                json={"action": "mark_delivered", "external_message_id": bad_id},
            )
            assert resp.status == 400


async def test_ai_orchestrator_reconcile_delivery_passes_external_message_id(
    tmp_path: Path,
) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(
        destination_id="out", success=False, disposition="uncertain", operation="create"
    )
    async with _bridge(tmp_path / "ai_reconcile.db", sink) as app:
        first = await app.pipeline.deliver_single("out", _update("Card", "k-ai"))
        assert first.delivery_id
        orch = AiOrchestrator(app)
        admin = User(user_id="u1", username="admin", role=Role.ADMIN)
        tool = orch._tools["reconcile_delivery"]
        assert "external_message_id" in tool.parameters["properties"]

        result = await orch._execute_tool(
            "reconcile_delivery",
            {
                "delivery_id": first.delivery_id,
                "action": "mark_delivered",
                "external_message_id": "ai-msg-555",
            },
            username="admin",
            user_role=Role.ADMIN,
            user=admin,
        )
        assert result["ok"] is True
        assert result["external_message_id"] == "ai-msg-555"
        assert result["external_message_id_bound"] is True
        assert await app.state.get_posted_message("out", "board") == "ai-msg-555"


async def test_reconcile_mark_delivered_does_not_clobber_newer_delivered_binding(
    tmp_path: Path,
) -> None:
    sink = AsyncMock()
    sink.send.side_effect = [
        DeliveryReceipt(
            destination_id="out", success=False, disposition="uncertain", operation="create"
        ),
        DeliveryReceipt(destination_id="out", success=True, external_message_id="newer-msg-id"),
    ]
    async with _bridge(tmp_path / "reconcile_no_clobber.db", sink) as app:
        older = await app.pipeline.deliver_single("out", _update("Older", "k1"))
        assert older.disposition == "uncertain" and older.delivery_id

        newer = await app.pipeline.deliver_single("out", _update("Newer", "k2"))
        assert newer.success
        await app.state.set_posted_message("out", "board", "newer-msg-id")

        res = await app.reconcile_delivery(
            older.delivery_id,
            "mark_delivered",
            external_message_id="stale-old-msg-id",
        )
        assert res["ok"] is True
        assert "external_message_id" not in res
        assert res["external_message_id_bound"] is False
        assert await app.state.get_posted_message("out", "board") == "newer-msg-id"


async def test_http_reconcile_accepts_and_validates_external_message_id(tmp_path: Path) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(
        destination_id="out", success=False, disposition="uncertain", operation="create"
    )
    async with _bridge(tmp_path / "http_reconcile.db", sink) as app:
        first = await app.pipeline.deliver_single("out", _update("Card", "k-http"))
        assert first.delivery_id

        web_app = create_web_app(app, api_token="secret-admin-token", ui_enabled=False)
        headers = {"Authorization": "Bearer secret-admin-token"}
        async with TestClient(TestServer(web_app)) as client:
            bad_type = await client.post(
                f"/api/v1/deliveries/{first.delivery_id}/reconcile",
                headers=headers,
                json={"action": "mark_delivered", "external_message_id": 12345},
            )
            assert bad_type.status == 400

            bad_combo = await client.post(
                f"/api/v1/deliveries/{first.delivery_id}/reconcile",
                headers=headers,
                json={"action": "resend", "external_message_id": "msg-77"},
            )
            assert bad_combo.status == 400

            ok_resp = await client.post(
                f"/api/v1/deliveries/{first.delivery_id}/reconcile",
                headers=headers,
                json={"action": "mark_delivered", "external_message_id": "msg-77"},
            )
            assert ok_resp.status == 200
            payload = await ok_resp.json()
            assert payload["ok"] is True
            assert payload["external_message_id"] == "msg-77"
            assert await app.state.get_posted_message("out", "board") == "msg-77"


# --- EDB-W8-08: Live duplicate claim path respects first_attempts_only when retries disabled ---


async def test_retry_disabled_live_claim_respects_first_attempts_only(tmp_path: Path) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    msg = OutboundMessage(title="dup-check", idempotency_key="same-key")
    async with _bridge(tmp_path / "no_retry.db", sink, retry_enabled=False) as app:
        # Simulate an already-attempted pending row (e.g. inherited from when retries were enabled).
        [(did, status)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": msg.model_dump(mode="json"),
                    "status": "pending",
                    "attempts": 1,
                    "max_attempts": 4,
                    "next_retry_at": PAST,
                }
            ]
        )
        assert did and status == "pending"

        # A live duplicate submission must NOT bypass delivery_retry_enabled=False and resend it.
        dup = await app.pipeline.deliver_single("out", msg)
        assert dup.success is False
        assert dup.disposition == "retry_queued"
        assert dup.error and "retries are disabled" in dup.error
        sink.send.assert_not_awaited()

        # Meanwhile a genuinely new first attempt (attempts=0) still delivers immediately.
        fresh = await app.pipeline.deliver_single(
            "out", OutboundMessage(title="fresh", idempotency_key="fresh-key")
        )
        assert fresh.success is True
        sink.send.assert_awaited_once()


# --- EDB-W8-10: Post-commit purge_finished_deliveries errors never mask committed outcomes ---


async def test_post_commit_purge_failure_does_not_mask_delivery_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    async with _bridge(tmp_path / "purge_fail.db", sink) as app:
        monkeypatch.setattr(
            app.state,
            "purge_finished_deliveries",
            AsyncMock(side_effect=RuntimeError("transient sqlite lock during purge")),
        )

        # 1) process_delivery_retries
        [(did1, _)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": OutboundMessage(title="one").model_dump(mode="json"),
                    "status": "pending",
                    "next_retry_at": PAST,
                }
            ]
        )
        summary = await app.process_delivery_retries()
        assert summary["delivered"] == 1
        item1 = await app.state.get_delivery_outbox_item(did1 or "")
        assert item1 and item1["status"] == "delivered"

        # 2) retry_delivery_now
        [(did2, _)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": OutboundMessage(title="two").model_dump(mode="json"),
                    "status": "dead_letter",
                    "attempts": 1,
                    "max_attempts": 1,
                }
            ]
        )
        retry_res = await app.retry_delivery_now(did2 or "")
        assert retry_res["ok"] is True
        assert retry_res["item"]["status"] == "delivered"

        # 3) dismiss_delivery
        [(did3, _)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": OutboundMessage(title="three").model_dump(mode="json"),
                    "status": "dead_letter",
                    "attempts": 1,
                    "max_attempts": 1,
                }
            ]
        )
        assert await app.dismiss_delivery(did3 or "") is True
        item3 = await app.state.get_delivery_outbox_item(did3 or "")
        assert item3 and item3["status"] == "dismissed"


async def test_post_commit_readback_failure_does_not_mask_retry_or_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = AsyncMock()
    sink.send.return_value = DeliveryReceipt(destination_id="out", success=True)
    async with _bridge(tmp_path / "readback_fail.db", sink) as app:
        [(did1, _)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": OutboundMessage(title="retry-rb").model_dump(mode="json"),
                    "status": "dead_letter",
                    "attempts": 1,
                    "max_attempts": 1,
                }
            ]
        )
        [(did2, _)] = await app.state.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": _update("reconcile-rb", "k-rb").model_dump(mode="json"),
                    "status": "uncertain",
                    "attempts": 1,
                    "max_attempts": 4,
                }
            ]
        )

        # Fail get_delivery_outbox_item on retry_delivery_now post-commit read-back
        orig_get_item = app.state.get_delivery_outbox_item
        monkeypatch.setattr(
            app.state,
            "get_delivery_outbox_item",
            AsyncMock(side_effect=RuntimeError("post-commit read error")),
        )
        retry_res = await app.retry_delivery_now(did1 or "")
        assert retry_res["ok"] is True
        assert retry_res["item"]["status"] == "delivered"

        # Allow initial existence check in reconcile_delivery, then fail post-commit read-backs
        calls = 0

        async def _flaky_get_item(delivery_id: str) -> dict[str, Any] | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                return await orig_get_item(delivery_id)
            raise RuntimeError("post-commit item read error")

        monkeypatch.setattr(app.state, "get_delivery_outbox_item", _flaky_get_item)
        monkeypatch.setattr(
            app.state,
            "get_posted_message",
            AsyncMock(side_effect=RuntimeError("post-commit posted_messages read error")),
        )
        rec_res = await app.reconcile_delivery(
            did2 or "", "mark_delivered", external_message_id="msg-rb-1"
        )
        assert rec_res["ok"] is True
        assert rec_res["outcome"] == "delivered"
        assert rec_res["external_message_id_bound"] is None
        monkeypatch.undo()
        assert await app.state.get_posted_message("out", "board") == "msg-rb-1"


# --- EDB-W8-11: Discord PATCH 200 with non-object JSON must succeed without retrying ---


class _FakeResponse:
    def __init__(self, status: int, body_text: str) -> None:
        self.status = status
        self._text = body_text
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def json(self) -> Any:
        return json.loads(self._text)

    def release(self) -> None:
        return None

    def close(self) -> None:
        return None


class _RecordingSession:
    def __init__(self, body_text: str) -> None:
        self._body_text = body_text
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((method, url))
        return _FakeResponse(200, self._body_text)


@pytest.mark.parametrize("sink_kind", ["webhook", "app"])
@pytest.mark.parametrize(
    "body_text",
    [
        "[]",
        '"ok"',
        "123",
        "true",
        "null",
        '{"id": null}',
        '{"id": "   "}',
        '{"id": []}',
        '{"id": {}}',
        '{"id": true}',
    ],
)
async def test_discord_patch_200_non_object_json_treated_as_accepted(
    tmp_path: Path, sink_kind: str, body_text: str
) -> None:
    store = StateStore(tmp_path / f"discord_{sink_kind}.db")
    await store.initialize()
    try:
        await store.set_posted_message("dest1", "board", "existing-123")
        guard = PermissionGuard(
            "discord", [Permission.STATE_READ, Permission.STATE_WRITE]
        )
        ctx = PluginContext(
            plugin_id="discord",
            settings={},
            guard=guard,
            state=ScopedState(guard, store),
            bus=AsyncMock(),
            timers=AsyncMock(),
            logger=AsyncMock(),
            targets=AsyncMock(),
            network_policy=OutboundNetworkPolicy(
                allow_private_networks=True,
                allowed_hosts=["127.0.0.1"],
            ),
        )
        session = _RecordingSession(body_text)
        msg = _update("Patched Title")
        if sink_kind == "webhook":
            sink = DiscordWebhookSink(ctx, session)  # type: ignore[arg-type]
            settings = {"webhook_url": "https://127.0.0.1/api/webhooks/1/tok"}
        else:
            sink = DiscordAppSink(ctx, session)  # type: ignore[arg-type]
            settings = {
                "channel_id": "42",
                "bot_token": "bot-tok",
                "api_base_url": "https://127.0.0.1/api/v10",
            }

        receipt = await sink.send(msg, destination_id="dest1", settings=settings)
        assert receipt.success is True
        assert receipt.updated is True
        assert receipt.disposition == "accepted"
        assert receipt.operation == "edit"
        assert receipt.external_message_id == "existing-123"
        assert len(session.calls) == 1
        assert session.calls[0][0] == "PATCH"
    finally:
        await store.close()


@pytest.mark.parametrize("sink_kind", ["webhook", "app"])
async def test_discord_patch_url_encodes_message_id_and_post_ignores_non_scalar_id(
    tmp_path: Path, sink_kind: str
) -> None:
    store = StateStore(tmp_path / f"discord_enc_{sink_kind}.db")
    await store.initialize()
    try:
        guard = PermissionGuard(
            "discord", [Permission.STATE_READ, Permission.STATE_WRITE]
        )
        ctx = PluginContext(
            plugin_id="discord",
            settings={},
            guard=guard,
            state=ScopedState(guard, store),
            bus=AsyncMock(),
            timers=AsyncMock(),
            logger=AsyncMock(),
            targets=AsyncMock(),
            network_policy=OutboundNetworkPolicy(
                allow_private_networks=True,
                allowed_hosts=["127.0.0.1"],
            ),
        )
        # 1) POST with malformed non-scalar {"id": []} must succeed with external_message_id=None
        post_session = _RecordingSession('{"id": []}')
        if sink_kind == "webhook":
            sink: Any = DiscordWebhookSink(ctx, post_session)  # type: ignore[arg-type]
            settings = {"webhook_url": "https://127.0.0.1/api/webhooks/1/tok"}
        else:
            sink = DiscordAppSink(ctx, post_session)  # type: ignore[arg-type]
            settings = {
                "channel_id": "42",
                "bot_token": "bot-tok",
                "api_base_url": "https://127.0.0.1/api/v10",
            }
        post_receipt = await sink.send(_update("Create"), destination_id="dest1", settings=settings)
        assert post_receipt.success is True
        assert post_receipt.external_message_id is None
        assert await store.get_posted_message("dest1", "board") is None

        # 2) PATCH URL-encodes any legacy/unusual stored message ID so it stays a single segment
        await store.set_posted_message("dest1", "board", "weird/id?x=1")
        patch_session = _RecordingSession('{"id": 99887766}')
        if sink_kind == "webhook":
            sink = DiscordWebhookSink(ctx, patch_session)  # type: ignore[arg-type]
        else:
            sink = DiscordAppSink(ctx, patch_session)  # type: ignore[arg-type]
        patch_receipt = await sink.send(_update("Edit"), destination_id="dest1", settings=settings)
        assert patch_receipt.success is True
        assert patch_receipt.external_message_id == "99887766"
        assert "weird%2Fid%3Fx%3D1" in patch_session.calls[0][1]
    finally:
        await store.close()


# --- EDB-W8-07: Bound protected superseding delivered history to newest delivered row ---


async def test_prune_finished_deliveries_bounds_superseded_history_growth(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "bound_history.db")
    await store.initialize()
    try:
        # Older uncertain row at lowest seq.
        [(uncertain_id, _)] = await store.enqueue_outbound(
            [
                {
                    "route_id": "r1",
                    "destination_id": "out",
                    "message": _update("old", "k-old").model_dump(mode="json"),
                    "status": "uncertain",
                    "attempts": 1,
                    "max_attempts": 4,
                }
            ]
        )
        assert uncertain_id

        # 30 newer delivered rows for the same (destination_id, update_key).
        delivered_ids: list[str] = []
        for idx in range(30):
            [(did, _)] = await store.enqueue_outbound(
                [
                    {
                        "route_id": "r1",
                        "destination_id": "out",
                        "message": _update(f"v{idx}", f"k-{idx}").model_dump(mode="json"),
                        "status": "pending",
                        "next_retry_at": PAST,
                    }
                ]
            )
            assert did
            claimed = await store.claim_due_deliveries(delivery_ids=[did], limit=1)
            assert len(claimed) == 1
            assert await store.mark_delivery_delivered(
                did,
                lease_owner=claimed[0]["lease_owner"],
                lease_generation=claimed[0]["lease_generation"],
            )
            delivered_ids.append(did)

        # With keep_recent=0, ONLY the single newest delivered row should be protected.
        deleted = await store.purge_finished_deliveries(keep_recent=0)
        assert deleted == 29

        remaining_delivered = await store.list_delivery_outbox(statuses=["delivered"], limit=100)
        assert [r["delivery_id"] for r in remaining_delivered] == [delivered_ids[-1]]

        # Same bound applies inside prune_old_records even with a large history.
        await store.prune_old_records(outbox_keep_recent=20)
        remaining_after_prune = await store.list_delivery_outbox(statuses=["delivered"], limit=100)
        assert [r["delivery_id"] for r in remaining_after_prune] == [delivered_ids[-1]]

        # Supersession protection for the older uncertain row remains intact.
        new_status = await store.reconcile_uncertain_delivery(uncertain_id, "resend")
        assert new_status == "dismissed"
    finally:
        await store.close()


async def test_legacy_db_upgrade_creates_composite_key_status_seq_index(tmp_path: Path) -> None:
    """Upgrading a pre-Wave-8 SQLite DB lacking delivery_outbox.seq creates the index cleanly."""
    db_path = tmp_path / "legacy_pre_wave8.db"
    async with aiosqlite.connect(db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE delivery_outbox (
                delivery_id TEXT PRIMARY KEY,
                route_id TEXT NOT NULL,
                destination_id TEXT NOT NULL,
                message_json TEXT NOT NULL,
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
        await conn.commit()

    store = StateStore(db_path)
    await store.initialize()
    try:
        conn = store._require_conn()
        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_delivery_outbox_key_status_seq'"
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
    finally:
        await store.close()
