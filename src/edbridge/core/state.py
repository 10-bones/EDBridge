"""Async SQLite persistence store (checkpoints, buffers, messages, history)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import AsyncIterator, Collection, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plugin_state (
    owner_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, key)
);

CREATE TABLE IF NOT EXISTS event_buffer (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id TEXT NOT NULL,
    event_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_buffer_route ON event_buffer (route_id, id);

CREATE TABLE IF NOT EXISTS posted_messages (
    destination_id TEXT NOT NULL,
    update_key TEXT NOT NULL,
    external_message_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (destination_id, update_key)
);

CREATE TABLE IF NOT EXISTS run_history (
    run_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    trigger_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    events_in INTEGER NOT NULL,
    messages_out INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    error TEXT,
    triggered_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_history_created ON run_history (created_at DESC);

CREATE TABLE IF NOT EXISTS seen_events (
    owner_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, event_id)
);

CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    cmdr_name TEXT,
    target_id TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS campaign_memberships (
    user_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    allowed_targets_json TEXT,
    allowed_destinations_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, campaign_id),
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS entity_states (
    entity_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS security_keys (
    key_name TEXT PRIMARY KEY,
    key_value TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trusted_plugins (
    plugin_id TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    api_version TEXT NOT NULL,
    code_sha256 TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    signed_at TEXT NOT NULL,
    signed_by TEXT NOT NULL,
    signature TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trusted_publishers (
    key_id TEXT PRIMARY KEY,
    publisher TEXT NOT NULL,
    public_key_pem TEXT NOT NULL,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_outbox (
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

CREATE TABLE IF NOT EXISTS delivery_revisions (
    destination_id TEXT NOT NULL,
    update_key TEXT NOT NULL,
    last_revision INTEGER NOT NULL DEFAULT 0,
    accepted_revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (destination_id, update_key)
);

CREATE TABLE IF NOT EXISTS delivery_idempotency (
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

CREATE INDEX IF NOT EXISTS idx_delivery_outbox_due
    ON delivery_outbox(status, next_retry_at);
"""


async def _run_cleanup_shielded(coro: Coroutine[Any, Any, None]) -> None:
    """Run transaction cleanup to completion even if the caller task is cancelled again."""
    task = asyncio.create_task(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    # Retrieve any non-cancellation exception so it is not silently dropped
    with contextlib.suppress(BaseException):
        task.result()


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    """Lightweight SQLite persistence backed by aiosqlite in WAL mode."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self.worker_id: str = f"worker-{uuid4().hex[:12]}"

    async def _open_connection(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    async def initialize(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # Use explicit transaction management (isolation_level=None) so compound
        # writes run inside BEGIN IMMEDIATE / COMMIT / ROLLBACK blocks and never
        # leak unrolled-back partial transactions into subsequent unrelated writes.
        self._conn = await self._open_connection()
        await self._conn.executescript(_SCHEMA)
        # Safe additive migrations for existing SQLite databases.
        # Note: initialize() deliberately does NOT reset 'processing' outbox rows —
        # secondary CLI processes opening the same DB must never invalidate live
        # delivery claims held by a running daemon. Lease recovery is handled
        # exclusively by recover_stale_processing_deliveries() in the active worker.
        async with self._transaction() as conn:
            async with conn.execute("PRAGMA table_info(run_history)") as cur:
                cols = {row["name"] for row in await cur.fetchall()}
            if "triggered_by" not in cols:
                await conn.execute("ALTER TABLE run_history ADD COLUMN triggered_by TEXT")

            async with conn.execute("PRAGMA table_info(delivery_outbox)") as cur:
                outbox_cols = {row["name"] for row in await cur.fetchall()}
            if "events_json" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN events_json TEXT")
            if "update_key" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN update_key TEXT")
            if "revision" not in outbox_cols:
                await conn.execute(
                    "ALTER TABLE delivery_outbox ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                )
            if "lease_owner" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN lease_owner TEXT")
            if "lease_generation" not in outbox_cols:
                await conn.execute(
                    "ALTER TABLE delivery_outbox "
                    "ADD COLUMN lease_generation INTEGER NOT NULL DEFAULT 0"
                )
            if "lease_until" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN lease_until TEXT")
            if "sending_started_at" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN sending_started_at TEXT")

            async with conn.execute("PRAGMA table_info(delivery_revisions)") as cur:
                rev_cols = {row["name"] for row in await cur.fetchall()}
            if "accepted_revision" not in rev_cols:
                await conn.execute(
                    "ALTER TABLE delivery_revisions "
                    "ADD COLUMN accepted_revision INTEGER NOT NULL DEFAULT 0"
                )

            # Backfill legacy update_or_create outbox rows (revision <= 0) created before
            # revision tracking existed, assigning positive monotonic revisions in FIFO order
            # so they are never falsely treated as superseded by an absent accepted_revision.
            async with conn.execute(
                """
                SELECT delivery_id, destination_id, update_key, message_json
                FROM delivery_outbox
                WHERE revision <= 0
                  AND (
                      (update_key IS NOT NULL AND update_key != '')
                      OR message_json LIKE '%update_or_create%'
                  )
                ORDER BY created_at ASC, rowid ASC
                """
            ) as cur:
                legacy_rows = await cur.fetchall()

            legacy_groups: dict[tuple[str, str], list[str]] = {}
            for lrow in legacy_rows:
                dest_id = str(lrow["destination_id"])
                ukey = str(lrow["update_key"] or "").strip()
                if not ukey:
                    try:
                        parsed_msg = json.loads(lrow["message_json"])
                    except Exception:
                        parsed_msg = None
                    if (
                        isinstance(parsed_msg, dict)
                        and parsed_msg.get("post_mode") == "update_or_create"
                        and parsed_msg.get("update_key")
                    ):
                        ukey = str(parsed_msg["update_key"]).strip()
                if ukey:
                    legacy_groups.setdefault((dest_id, ukey), []).append(str(lrow["delivery_id"]))

            for (dest_id, ukey), delivery_ids in legacy_groups.items():
                async with conn.execute(
                    """
                    SELECT last_revision FROM delivery_revisions
                    WHERE destination_id = ? AND update_key = ?
                    """,
                    (dest_id, ukey),
                ) as cur:
                    rev_row = await cur.fetchone()
                existing_last = int(rev_row["last_revision"]) if rev_row is not None else 0
                if existing_last == 0:
                    assigned_rev = 0
                    for did in delivery_ids:
                        assigned_rev += 1
                        await conn.execute(
                            """
                            UPDATE delivery_outbox
                            SET update_key = ?, revision = ?
                            WHERE delivery_id = ?
                            """,
                            (ukey, assigned_rev, did),
                        )
                    await conn.execute(
                        """
                        INSERT INTO delivery_revisions (
                            destination_id, update_key, last_revision, accepted_revision
                        )
                        VALUES (?, ?, ?, 0)
                        ON CONFLICT(destination_id, update_key) DO UPDATE SET
                            last_revision = MAX(
                                delivery_revisions.last_revision, excluded.last_revision
                            )
                        """,
                        (dest_id, ukey, assigned_rev),
                    )
                else:
                    # Newer positive revisions already exist; preserve ordering by keeping
                    # legacy revision=0 while ensuring update_key is populated.
                    for did in delivery_ids:
                        await conn.execute(
                            """
                            UPDATE delivery_outbox
                            SET update_key = ?
                            WHERE delivery_id = ? AND (update_key IS NULL OR update_key = '')
                            """,
                            (ukey, did),
                        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("StateStore is not initialized. Call initialize() first.")
        return self._conn

    async def _recover_poisoned_connection(self) -> None:
        """Replace a file-backed connection left in an unrecoverable transaction state."""
        if self.db_path == ":memory:":
            if self._conn is not None and self._conn.in_transaction:
                with contextlib.suppress(BaseException):
                    await self._conn.execute("ROLLBACK")
            return
        old = self._conn
        self._conn = None
        if old is not None:
            with contextlib.suppress(BaseException):
                await old.close()
        self._conn = await self._open_connection()

    async def _settle_and_rollback(
        self,
        conn: aiosqlite.Connection,
        pending_op: asyncio.Task[Any] | None = None,
    ) -> None:
        """Wait for any in-flight SQLite worker op to settle, then roll back if active."""
        if pending_op is not None and not pending_op.done():
            with contextlib.suppress(BaseException):
                await pending_op
        # FIFO fence on the single aiosqlite worker thread so any queued statement
        # from a cancelled transaction body completes before checking in_transaction.
        with contextlib.suppress(BaseException):
            await conn.execute("SELECT 1")
        if conn.in_transaction:
            try:
                await conn.execute("ROLLBACK")
            except BaseException:
                logger.warning(
                    "SQLite ROLLBACK failed after transaction error; recovering connection",
                    exc_info=True,
                )
                await self._recover_poisoned_connection()
                return
        if conn.in_transaction:
            logger.warning(
                "SQLite connection remained in transaction after ROLLBACK; recovering connection"
            )
            await self._recover_poisoned_connection()

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialize writes in an explicit SQLite transaction with cancellation-safe rollback."""
        async with self._write_lock:
            conn = self._require_conn()
            if conn.in_transaction:
                await _run_cleanup_shielded(self._settle_and_rollback(conn, None))
                conn = self._require_conn()

            begin_task = asyncio.create_task(conn.execute("BEGIN IMMEDIATE"))
            commit_task: asyncio.Task[Any] | None = None
            try:
                await asyncio.shield(begin_task)
                yield conn
                commit_task = asyncio.create_task(conn.execute("COMMIT"))
                await asyncio.shield(commit_task)
            except BaseException:
                active_pending = commit_task if commit_task is not None else begin_task
                await _run_cleanup_shielded(self._settle_and_rollback(conn, active_pending))
                raise

    # --- Plugin scoped KV state ---

    async def get_state(self, owner_id: str, key: str, default: Any = None) -> Any:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT value_json FROM plugin_state WHERE owner_id = ? AND key = ?",
            (owner_id, key),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return default
        return json.loads(row["value_json"])

    async def set_state(self, owner_id: str, key: str, value: Any) -> None:
        payload = json.dumps(value, default=str)
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO plugin_state (owner_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(owner_id, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (owner_id, key, payload, _iso_now()),
            )

    async def delete_state(self, owner_id: str, key: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM plugin_state WHERE owner_id = ? AND key = ?",
                (owner_id, key),
            )

    async def list_state(self, owner_id: str) -> dict[str, Any]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT key, value_json FROM plugin_state WHERE owner_id = ?",
            (owner_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    # --- Event buffer (debounced batches & timed digests) ---

    async def buffer_event(self, route_id: str, event_json: str) -> int:
        async with self._transaction() as conn:
            async with conn.execute(
                "INSERT INTO event_buffer (route_id, event_json, created_at) VALUES (?, ?, ?)",
                (route_id, event_json, _iso_now()),
            ) as cur:
                rowid = int(cur.lastrowid or 0)
            return rowid

    async def drain_buffered_events(self, route_id: str) -> list[str]:
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT id, event_json FROM event_buffer WHERE route_id = ? ORDER BY id ASC",
                (route_id,),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return []
            max_id = rows[-1]["id"]
            await conn.execute(
                "DELETE FROM event_buffer WHERE route_id = ? AND id <= ?",
                (route_id, max_id),
            )
            return [row["event_json"] for row in rows]

    async def peek_buffered_events(self, route_id: str) -> list[str]:
        """Return buffered event JSON strings without deleting them (for dry-runs)."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT event_json FROM event_buffer WHERE route_id = ? ORDER BY id ASC",
            (route_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [row["event_json"] for row in rows]

    async def peek_buffered_events_with_ids(self, route_id: str) -> list[tuple[int, str]]:
        """Return ``(row_id, event_json)`` pairs in FIFO order without deleting them."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT id, event_json FROM event_buffer WHERE route_id = ? ORDER BY id ASC",
            (route_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [(int(row["id"]), str(row["event_json"])) for row in rows]

    async def delete_buffered_event_ids(self, route_id: str, row_ids: list[int]) -> int:
        """Delete specific buffered event rows by ID after durable processing."""
        if not row_ids:
            return 0
        placeholders = ", ".join("?" for _ in row_ids)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"DELETE FROM event_buffer WHERE route_id = ? AND id IN ({placeholders})",
                (route_id, *row_ids),
            )
            return int(cur.rowcount or 0)

    async def list_buffered_route_ids(self) -> list[str]:
        """Return distinct route IDs that currently have buffered events pending."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT DISTINCT route_id FROM event_buffer ORDER BY route_id ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [str(row["route_id"]) for row in rows]

    async def count_buffered_events(self, route_id: str) -> int:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT COUNT(*) AS cnt FROM event_buffer WHERE route_id = ?",
            (route_id,),
        ) as cur:
            row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    # --- Posted message references (for update_or_create / PATCH) ---

    async def get_posted_message(self, destination_id: str, update_key: str) -> str | None:
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT external_message_id FROM posted_messages
            WHERE destination_id = ? AND update_key = ?
            """,
            (destination_id, update_key),
        ) as cur:
            row = await cur.fetchone()
        return str(row["external_message_id"]) if row else None

    async def set_posted_message(
        self, destination_id: str, update_key: str, external_message_id: str
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO posted_messages
                    (destination_id, update_key, external_message_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(destination_id, update_key) DO UPDATE SET
                    external_message_id = excluded.external_message_id,
                    updated_at = excluded.updated_at
                """,
                (destination_id, update_key, external_message_id, _iso_now()),
            )

    async def delete_posted_message(self, destination_id: str, update_key: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM posted_messages WHERE destination_id = ? AND update_key = ?",
                (destination_id, update_key),
            )

    # --- Run history ---

    async def record_run(
        self,
        *,
        run_id: str,
        route_id: str,
        trigger_mode: str,
        status: str,
        events_in: int,
        messages_out: int,
        duration_ms: float,
        error: str | None = None,
        triggered_by: str | None = None,
        created_at: str | None = None,
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO run_history
                    (run_id, route_id, trigger_mode, status, events_in, messages_out,
                     duration_ms, error, triggered_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    route_id,
                    trigger_mode,
                    status,
                    events_in,
                    messages_out,
                    duration_ms,
                    error,
                    triggered_by,
                    created_at or _iso_now(),
                ),
            )

    async def get_run_history(
        self, limit: int = 50, route_id: str | None = None
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        if route_id is not None:
            query = "SELECT * FROM run_history WHERE route_id = ? ORDER BY created_at DESC LIMIT ?"
            params: tuple[Any, ...] = (route_id, limit)
        else:
            query = "SELECT * FROM run_history ORDER BY created_at DESC LIMIT ?"
            params = (limit,)
        async with conn.execute(query, params) as cur:
            rows = await cur.fetchall()
        return [dict(row) for row in rows]

    # --- Event deduplication ---

    async def is_event_seen(self, owner_id: str, event_id: str) -> bool:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT 1 FROM seen_events WHERE owner_id = ? AND event_id = ?",
            (owner_id, event_id),
        ) as cur:
            return (await cur.fetchone()) is not None

    async def mark_event_seen(self, owner_id: str, event_id: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO seen_events (owner_id, event_id, seen_at)
                VALUES (?, ?, ?)
                """,
                (owner_id, event_id, _iso_now()),
            )

    async def reserve_idempotency_key(self, owner_id: str, event_id: str) -> bool:
        """Atomically claim an idempotency key before invoking an external sink.

        Returns ``True`` if this caller exclusively claimed the key, or ``False``
        if another caller has already claimed or completed it.
        """
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO seen_events (owner_id, event_id, seen_at)
                VALUES (?, ?, ?)
                """,
                (owner_id, event_id, _iso_now()),
            )
            return (cur.rowcount or 0) > 0

    async def release_idempotency_key(self, owner_id: str, event_id: str) -> None:
        """Release a reserved idempotency key after a pre-acceptance delivery failure."""
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM seen_events WHERE owner_id = ? AND event_id = ?",
                (owner_id, event_id),
            )

    # --- Stateful delivery idempotency leases (reserved -> sending -> accepted / uncertain) ---

    async def acquire_idempotency_lease(
        self, destination_id: str, idempotency_key: str, owner_token: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically acquire a durable idempotency lease before external delivery.

        Returns ``(True, None)`` if this caller exclusively acquired the lease in
        ``reserved`` state, or ``(False, existing_record)`` if another lease or
        completed delivery already exists.
        """
        now = _iso_now()
        legacy_owner = f"idempotency:{destination_id}"
        async with self._transaction() as conn:
            async with conn.execute(
                """
                SELECT destination_id, idempotency_key, owner_token, state,
                       external_message_id, updated, error, created_at, updated_at
                FROM delivery_idempotency
                WHERE destination_id = ? AND idempotency_key = ?
                """,
                (destination_id, idempotency_key),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                rec = dict(row)
                rec["updated"] = bool(rec["updated"])
                return False, rec

            # Backwards-compatibility with historical accepted keys recorded in seen_events.
            async with conn.execute(
                "SELECT seen_at FROM seen_events WHERE owner_id = ? AND event_id = ?",
                (legacy_owner, idempotency_key),
            ) as cur:
                seen_row = await cur.fetchone()
            if seen_row is not None:
                return False, {
                    "destination_id": destination_id,
                    "idempotency_key": idempotency_key,
                    "owner_token": "legacy",
                    "state": "accepted",
                    "external_message_id": None,
                    "updated": False,
                    "error": None,
                    "created_at": seen_row["seen_at"],
                    "updated_at": seen_row["seen_at"],
                }

            await conn.execute(
                """
                INSERT INTO delivery_idempotency (
                    destination_id, idempotency_key, owner_token, state,
                    external_message_id, updated, error, created_at, updated_at
                )
                VALUES (?, ?, ?, 'reserved', NULL, 0, NULL, ?, ?)
                """,
                (destination_id, idempotency_key, owner_token, now, now),
            )
            return True, None

    async def mark_idempotency_sending(
        self, destination_id: str, idempotency_key: str, owner_token: str
    ) -> bool:
        """Transition a ``reserved`` idempotency lease to ``sending`` right before sink.send()."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE delivery_idempotency
                SET state = 'sending', updated_at = ?
                WHERE destination_id = ? AND idempotency_key = ?
                  AND owner_token = ? AND state = 'reserved'
                """,
                (_iso_now(), destination_id, idempotency_key, owner_token),
            )
            return (cur.rowcount or 0) > 0

    async def mark_idempotency_accepted(
        self,
        destination_id: str,
        idempotency_key: str,
        owner_token: str,
        *,
        external_message_id: str | None = None,
        updated: bool = False,
    ) -> None:
        """Finalize an idempotency lease as ``accepted`` after confirmed remote delivery."""
        now = _iso_now()
        legacy_owner = f"idempotency:{destination_id}"
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO delivery_idempotency (
                    destination_id, idempotency_key, owner_token, state,
                    external_message_id, updated, error, created_at, updated_at
                )
                VALUES (?, ?, ?, 'accepted', ?, ?, NULL, ?, ?)
                ON CONFLICT(destination_id, idempotency_key) DO UPDATE SET
                    owner_token = excluded.owner_token,
                    state = 'accepted',
                    external_message_id = excluded.external_message_id,
                    updated = excluded.updated,
                    error = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    destination_id,
                    idempotency_key,
                    owner_token,
                    external_message_id,
                    1 if updated else 0,
                    now,
                    now,
                ),
            )
            await conn.execute(
                "INSERT OR IGNORE INTO seen_events (owner_id, event_id, seen_at) VALUES (?, ?, ?)",
                (legacy_owner, idempotency_key, now),
            )

    async def mark_idempotency_uncertain(
        self,
        destination_id: str,
        idempotency_key: str,
        owner_token: str,
        *,
        error: str,
    ) -> None:
        """Mark an interrupted in-flight idempotency lease as ``uncertain``."""
        async with self._transaction() as conn:
            await conn.execute(
                """
                UPDATE delivery_idempotency
                SET state = 'uncertain', error = ?, updated_at = ?
                WHERE destination_id = ? AND idempotency_key = ?
                  AND owner_token = ? AND state IN ('reserved', 'sending')
                """,
                (error, _iso_now(), destination_id, idempotency_key, owner_token),
            )

    async def release_idempotency_lease(
        self, destination_id: str, idempotency_key: str, owner_token: str
    ) -> bool:
        """Delete an unaccepted idempotency lease so a subsequent caller may retry."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                DELETE FROM delivery_idempotency
                WHERE destination_id = ? AND idempotency_key = ?
                  AND owner_token = ? AND state IN ('reserved', 'sending')
                """,
                (destination_id, idempotency_key, owner_token),
            )
            return (cur.rowcount or 0) > 0

    async def release_uncertain_idempotency_lease(
        self, destination_id: str, idempotency_key: str
    ) -> bool:
        """Delete an ``uncertain`` idempotency lease during explicit operator manual retry."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                DELETE FROM delivery_idempotency
                WHERE destination_id = ? AND idempotency_key = ? AND state = 'uncertain'
                """,
                (destination_id, idempotency_key),
            )
            return (cur.rowcount or 0) > 0

    async def get_idempotency_lease(
        self, destination_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        """Inspect the current durable idempotency record for ``(destination_id, key)``."""
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT destination_id, idempotency_key, owner_token, state,
                   external_message_id, updated, error, created_at, updated_at
            FROM delivery_idempotency
            WHERE destination_id = ? AND idempotency_key = ?
            """,
            (destination_id, idempotency_key),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        rec = dict(row)
        rec["updated"] = bool(rec["updated"])
        return rec

    # --- Users & Sessions (RBAC for remote group mode) ---

    async def count_users(self, role: str | None = None) -> int:
        conn = self._require_conn()
        if role is not None:
            async with conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = ? AND disabled = 0", (role,)
            ) as cur:
                row = await cur.fetchone()
        else:
            async with conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE disabled = 0"
            ) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    async def create_user(
        self,
        *,
        username: str,
        password_hash: str,
        role: str,
        cmdr_name: str | None = None,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        uid = str(uuid4())
        now = _iso_now()
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO users (
                    user_id, username, password_hash, role,
                    cmdr_name, target_id, disabled, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (uid, username, password_hash, role, cmdr_name, target_id, now),
            )
        return {
            "user_id": uid,
            "username": username,
            "role": role,
            "cmdr_name": cmdr_name,
            "target_id": target_id,
            "disabled": False,
        }

    async def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute("SELECT * FROM users WHERE username = ?", (username,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["disabled"] = bool(d["disabled"])
        return d

    async def list_users(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT user_id, username, role, cmdr_name, target_id, disabled, created_at FROM users"
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["disabled"] = bool(d["disabled"])
            out.append(d)
        return out

    async def delete_user(self, user_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
            return (cur.rowcount or 0) > 0

    async def update_user(
        self,
        user_id: str,
        *,
        role: str | None = None,
        disabled: bool | None = None,
        cmdr_name: str | None = None,
        password_hash: str | None = None,
    ) -> bool:
        sets: list[str] = []
        params: list[Any] = []
        if role is not None:
            sets.append("role = ?")
            params.append(role)
        if disabled is not None:
            sets.append("disabled = ?")
            params.append(1 if disabled else 0)
        if cmdr_name is not None:
            sets.append("cmdr_name = ?")
            params.append(cmdr_name)
        if password_hash is not None:
            sets.append("password_hash = ?")
            params.append(password_hash)
        if not sets:
            return True
        params.append(user_id)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"UPDATE users SET {', '.join(sets)} WHERE user_id = ?", params
            )
            return (cur.rowcount or 0) > 0

    async def get_user_memberships(self, user_id: str) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM campaign_memberships WHERE user_id = ?", (user_id,)
        ) as cur:
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "user_id": r["user_id"],
                    "campaign_id": r["campaign_id"],
                    "permissions": json.loads(r["permissions_json"]),
                    "allowed_targets": (
                        json.loads(r["allowed_targets_json"])
                        if r["allowed_targets_json"] is not None
                        else None
                    ),
                    "allowed_destinations": (
                        json.loads(r["allowed_destinations_json"])
                        if r["allowed_destinations_json"] is not None
                        else None
                    ),
                }
            )
        return out

    async def list_all_memberships(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute("SELECT * FROM campaign_memberships") as cur:
            rows = await cur.fetchall()
        return [
            {
                "user_id": r["user_id"],
                "campaign_id": r["campaign_id"],
                "permissions": json.loads(r["permissions_json"]),
                "allowed_targets": (
                    json.loads(r["allowed_targets_json"])
                    if r["allowed_targets_json"] is not None
                    else None
                ),
                "allowed_destinations": (
                    json.loads(r["allowed_destinations_json"])
                    if r["allowed_destinations_json"] is not None
                    else None
                ),
            }
            for r in rows
        ]

    async def set_campaign_membership(
        self,
        user_id: str,
        campaign_id: str,
        *,
        permissions: list[str],
        allowed_targets: list[str] | None = None,
        allowed_destinations: list[str] | None = None,
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO campaign_memberships
                    (user_id, campaign_id, permissions_json, allowed_targets_json,
                     allowed_destinations_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, campaign_id) DO UPDATE SET
                    permissions_json = excluded.permissions_json,
                    allowed_targets_json = excluded.allowed_targets_json,
                    allowed_destinations_json = excluded.allowed_destinations_json,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    campaign_id,
                    json.dumps(sorted(set(permissions))),
                    json.dumps(sorted(set(allowed_targets)))
                    if allowed_targets is not None
                    else None,
                    (
                        json.dumps(sorted(set(allowed_destinations)))
                        if allowed_destinations is not None
                        else None
                    ),
                    _iso_now(),
                ),
            )

    async def delete_campaign_membership(self, user_id: str, campaign_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM campaign_memberships WHERE user_id = ? AND campaign_id = ?",
                (user_id, campaign_id),
            )
            return (cur.rowcount or 0) > 0

    async def create_session(self, token_hash: str, user_id: str, ttl_seconds: int) -> None:
        now = datetime.now(UTC)
        exp = now + timedelta(seconds=ttl_seconds)
        async with self._transaction() as conn:
            await conn.execute(
                (
                    "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) "
                    "VALUES (?, ?, ?, ?)"
                ),
                (token_hash, user_id, exp.isoformat(), now.isoformat()),
            )

    async def get_user_by_session(self, token_hash: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        now = _iso_now()
        async with conn.execute(
            """
            SELECT u.user_id, u.username, u.role, u.cmdr_name, u.target_id, u.disabled
            FROM sessions s JOIN users u ON s.user_id = u.user_id
            WHERE s.token_hash = ? AND s.expires_at > ?
            """,
            (token_hash, now),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["disabled"] = bool(d["disabled"])
        return d

    async def delete_session(self, token_hash: str) -> None:
        async with self._transaction() as conn:
            await conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    async def delete_user_sessions(self, user_id: str) -> int:
        """Revoke every active session belonging to ``user_id``."""
        async with self._transaction() as conn:
            cur = await conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            return int(cur.rowcount or 0)

    # --- Entity states (group dashboard snapshots) ---

    async def upsert_entity_state(
        self,
        *,
        entity_id: str,
        entity_type: str,
        source_id: str,
        target_id: str | None,
        state: dict[str, Any],
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO entity_states
                    (entity_id, entity_type, source_id, target_id, state_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    entity_type = excluded.entity_type,
                    source_id = excluded.source_id,
                    target_id = excluded.target_id,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (
                    entity_id,
                    entity_type,
                    source_id,
                    target_id,
                    json.dumps(state, default=str),
                    _iso_now(),
                ),
            )

    async def list_entity_states(self, entity_type: str | None = None) -> list[dict[str, Any]]:
        conn = self._require_conn()
        if entity_type:
            async with conn.execute(
                "SELECT * FROM entity_states WHERE entity_type = ? ORDER BY updated_at DESC",
                (entity_type,),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with conn.execute(
                "SELECT * FROM entity_states ORDER BY updated_at DESC"
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "entity_id": r["entity_id"],
                "entity_type": r["entity_type"],
                "source_id": r["source_id"],
                "target_id": r["target_id"],
                "state": json.loads(r["state_json"]),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    # --- Security keys & signed plugin registry ---

    async def get_or_create_security_key(self, key_name: str) -> str:
        """Fetch an installation-bound CSPRNG secret or generate and persist one."""
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT key_value FROM security_keys WHERE key_name = ?",
                (key_name,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                return str(row["key_value"])
            new_value = secrets.token_hex(32)
            await conn.execute(
                """
                INSERT OR IGNORE INTO security_keys (key_name, key_value, created_at)
                VALUES (?, ?, ?)
                """,
                (key_name, new_value, _iso_now()),
            )
            async with conn.execute(
                "SELECT key_value FROM security_keys WHERE key_name = ?",
                (key_name,),
            ) as cur:
                row = await cur.fetchone()
            return str(row["key_value"]) if row is not None else new_value

    async def save_trusted_plugin(self, record: dict[str, Any]) -> None:
        """Persist a signed plugin trust record."""
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO trusted_plugins (
                    plugin_id, version, api_version, code_sha256,
                    manifest_sha256, signed_at, signed_by, signature
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(plugin_id) DO UPDATE SET
                    version = excluded.version,
                    api_version = excluded.api_version,
                    code_sha256 = excluded.code_sha256,
                    manifest_sha256 = excluded.manifest_sha256,
                    signed_at = excluded.signed_at,
                    signed_by = excluded.signed_by,
                    signature = excluded.signature
                """,
                (
                    record["plugin_id"],
                    record["version"],
                    record["api_version"],
                    record["code_sha256"],
                    record["manifest_sha256"],
                    record["signed_at"],
                    record.get("signed_by", "local"),
                    record["signature"],
                ),
            )

    async def get_trusted_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM trusted_plugins WHERE plugin_id = ?",
            (plugin_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_trusted_plugins(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM trusted_plugins ORDER BY plugin_id ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_trusted_plugin(self, plugin_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM trusted_plugins WHERE plugin_id = ?",
                (plugin_id,),
            )
            return cur.rowcount > 0

    # --- Trusted Ed25519 publisher public keys ---

    async def save_trusted_publisher(
        self, *, key_id: str, publisher: str, public_key_pem: str
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO trusted_publishers (key_id, publisher, public_key_pem, added_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key_id) DO UPDATE SET
                    publisher = excluded.publisher,
                    public_key_pem = excluded.public_key_pem,
                    added_at = excluded.added_at
                """,
                (key_id, publisher, public_key_pem, _iso_now()),
            )

    async def get_trusted_publisher(self, key_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM trusted_publishers WHERE key_id = ?",
            (key_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_trusted_publishers(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM trusted_publishers ORDER BY publisher ASC, key_id ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_trusted_publisher(self, key_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM trusted_publishers WHERE key_id = ?",
                (key_id,),
            )
            return cur.rowcount > 0

    # --- Delivery retry & dead-letter outbox ---

    @staticmethod
    def _row_to_delivery(row: aiosqlite.Row) -> dict[str, Any]:
        keys = set(row.keys())
        raw_events = row["events_json"] if "events_json" in keys else None
        update_key = row["update_key"] if "update_key" in keys else None
        revision = int(row["revision"]) if "revision" in keys and row["revision"] is not None else 0
        message = json.loads(row["message_json"])
        if not isinstance(message, dict):
            raise ValueError("delivery message_json must decode to a JSON object")
        events = json.loads(raw_events) if raw_events else []
        if not isinstance(events, list):
            raise ValueError("delivery events_json must decode to a JSON list")
        return {
            "delivery_id": row["delivery_id"],
            "route_id": row["route_id"],
            "destination_id": row["destination_id"],
            "message": message,
            "events": events,
            "update_key": update_key,
            "revision": revision,
            "status": row["status"],
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "next_retry_at": row["next_retry_at"],
            "last_error": row["last_error"],
            "lease_owner": row["lease_owner"] if "lease_owner" in keys else None,
            "lease_generation": int(row["lease_generation"])
            if "lease_generation" in keys and row["lease_generation"] is not None
            else 0,
            "lease_until": row["lease_until"] if "lease_until" in keys else None,
            "sending_started_at": (
                row["sending_started_at"] if "sending_started_at" in keys else None
            ),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @classmethod
    def _row_to_delivery_safe(cls, row: aiosqlite.Row) -> dict[str, Any]:
        """Decode an outbox row without raising if stored JSON is corrupt."""
        try:
            return cls._row_to_delivery(row)
        except Exception as exc:
            keys = set(row.keys())
            return {
                "delivery_id": row["delivery_id"],
                "route_id": row["route_id"],
                "destination_id": row["destination_id"],
                "message": {"_corrupt": True, "_error": str(exc)},
                "events": [],
                "update_key": row["update_key"] if "update_key" in keys else None,
                "revision": int(row["revision"])
                if "revision" in keys and row["revision"] is not None
                else 0,
                "status": row["status"],
                "attempts": int(row["attempts"]),
                "max_attempts": int(row["max_attempts"]),
                "next_retry_at": row["next_retry_at"],
                "last_error": row["last_error"] or f"Corrupt outbox record: {exc}",
                "lease_owner": row["lease_owner"] if "lease_owner" in keys else None,
                "lease_generation": int(row["lease_generation"])
                if "lease_generation" in keys and row["lease_generation"] is not None
                else 0,
                "lease_until": row["lease_until"] if "lease_until" in keys else None,
                "sending_started_at": (
                    row["sending_started_at"] if "sending_started_at" in keys else None
                ),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    @staticmethod
    async def _allocate_revision_in_tx(
        conn: aiosqlite.Connection,
        destination_id: str,
        update_key: str,
        *,
        explicit_revision: int | None = None,
    ) -> int:
        if explicit_revision is not None:
            rev = int(explicit_revision)
            await conn.execute(
                """
                INSERT INTO delivery_revisions (destination_id, update_key, last_revision)
                VALUES (?, ?, ?)
                ON CONFLICT(destination_id, update_key) DO UPDATE SET
                    last_revision = MAX(delivery_revisions.last_revision, excluded.last_revision)
                """,
                (destination_id, update_key, rev),
            )
            return rev
        await conn.execute(
            """
            INSERT INTO delivery_revisions (destination_id, update_key, last_revision)
            VALUES (?, ?, 1)
            ON CONFLICT(destination_id, update_key) DO UPDATE SET
                last_revision = delivery_revisions.last_revision + 1
            """,
            (destination_id, update_key),
        )
        async with conn.execute(
            """
            SELECT last_revision FROM delivery_revisions
            WHERE destination_id = ? AND update_key = ?
            """,
            (destination_id, update_key),
        ) as cur:
            row = await cur.fetchone()
        return int(row["last_revision"]) if row is not None else 1

    async def next_update_revision(self, destination_id: str, update_key: str) -> int:
        """Allocate a monotonically increasing revision for ``(destination_id, update_key)``."""
        async with self._transaction() as conn:
            return await self._allocate_revision_in_tx(conn, destination_id, update_key)

    async def get_accepted_update_revision(
        self, destination_id: str, update_key: str
    ) -> int | None:
        """Return the highest accepted positive revision, or ``None`` if none accepted yet."""
        conn = self._require_conn()
        async with conn.execute(
            """
            SELECT accepted_revision FROM delivery_revisions
            WHERE destination_id = ? AND update_key = ?
            """,
            (destination_id, update_key),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        val = int(row["accepted_revision"])
        return val if val > 0 else None

    async def record_accepted_update_revision(
        self, destination_id: str, update_key: str, revision: int
    ) -> int:
        """Persist ``accepted_revision`` and dismiss older pending outbox retries atomically."""
        rev = int(revision)
        now = _iso_now()
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO delivery_revisions (
                    destination_id, update_key, last_revision, accepted_revision
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(destination_id, update_key) DO UPDATE SET
                    last_revision = MAX(delivery_revisions.last_revision, excluded.last_revision),
                    accepted_revision = MAX(
                        delivery_revisions.accepted_revision, excluded.accepted_revision
                    )
                """,
                (destination_id, update_key, rev, rev),
            )
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = 'dismissed', next_retry_at = NULL,
                    last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                    updated_at = ?
                WHERE destination_id = ? AND update_key = ?
                  AND status = 'pending' AND revision < ?
                """,
                (now, destination_id, update_key, rev),
            )
            return int(cur.rowcount or 0)

    async def enqueue_delivery_retry_with_status(
        self,
        *,
        route_id: str,
        destination_id: str,
        message_dict: dict[str, Any],
        error: str,
        max_attempts: int = 4,
        next_retry_at: str | None = None,
        delivery_id: str | None = None,
        events: list[dict[str, Any]] | None = None,
        update_key: str | None = None,
        revision: int | None = None,
        status_override: str | None = None,
    ) -> tuple[str, str]:
        """Enqueue a failed or uncertain delivery and return ``(delivery_id, persisted_status)``."""
        did = delivery_id or str(uuid4())
        now = _iso_now()
        capped_max = max(1, int(max_attempts))
        if status_override == "uncertain":
            status = "uncertain"
            retry_ts = None
        else:
            status = "dead_letter" if capped_max <= 1 or next_retry_at is None else "pending"
            retry_ts = None if status == "dead_letter" else next_retry_at
        events_json = json.dumps(events, default=str) if events else None
        message_json = json.dumps(message_dict, default=str)
        async with self._transaction() as conn:
            rev = 0
            if update_key:
                if revision is not None and int(revision) <= 0:
                    rev = 0
                else:
                    rev = await self._allocate_revision_in_tx(
                        conn,
                        destination_id,
                        update_key,
                        explicit_revision=revision,
                    )
                # Check if a newer or equal revision has already been accepted remotely,
                # or if a strictly newer revision exists in the outbox.
                async with conn.execute(
                    """
                    SELECT accepted_revision FROM delivery_revisions
                    WHERE destination_id = ? AND update_key = ?
                    """,
                    (destination_id, update_key),
                ) as cur:
                    rev_row = await cur.fetchone()
                accepted_rev = int(rev_row["accepted_revision"]) if rev_row is not None else 0
                async with conn.execute(
                    """
                    SELECT 1 FROM delivery_outbox
                    WHERE destination_id = ? AND update_key = ?
                      AND revision > ? AND status IN ('pending', 'processing', 'delivered')
                    LIMIT 1
                    """,
                    (destination_id, update_key, rev),
                ) as cur:
                    newer_exists = (await cur.fetchone()) is not None
                if (accepted_rev > 0 and accepted_rev >= rev) or newer_exists:
                    status = "dismissed"
                    retry_ts = None
                    error = f"{error} [superseded by newer update]"
                elif status != "uncertain":
                    await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'dismissed', next_retry_at = NULL,
                            last_error = COALESCE(last_error, '')
                                || ' [superseded by newer update]',
                            updated_at = ?
                        WHERE destination_id = ? AND update_key = ?
                          AND status = 'pending' AND revision < ?
                        """,
                        (now, destination_id, update_key, rev),
                    )
            await conn.execute(
                """
                INSERT INTO delivery_outbox (
                    delivery_id, route_id, destination_id, message_json, events_json, update_key,
                    revision, status, attempts, max_attempts, next_retry_at, last_error,
                    lease_owner, lease_generation, lease_until, sending_started_at,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, NULL, ?, ?)
                """,
                (
                    did,
                    route_id,
                    destination_id,
                    message_json,
                    events_json,
                    update_key,
                    rev,
                    status,
                    1,
                    capped_max,
                    retry_ts,
                    error,
                    now,
                    now,
                ),
            )
        return did, status

    async def enqueue_delivery_retry(
        self,
        *,
        route_id: str,
        destination_id: str,
        message_dict: dict[str, Any],
        error: str,
        max_attempts: int = 4,
        next_retry_at: str | None = None,
        delivery_id: str | None = None,
        events: list[dict[str, Any]] | None = None,
        update_key: str | None = None,
        revision: int | None = None,
    ) -> str:
        did, _status = await self.enqueue_delivery_retry_with_status(
            route_id=route_id,
            destination_id=destination_id,
            message_dict=message_dict,
            error=error,
            max_attempts=max_attempts,
            next_retry_at=next_retry_at,
            delivery_id=delivery_id,
            events=events,
            update_key=update_key,
            revision=revision,
        )
        return did

    async def supersede_pending_update_key(
        self,
        destination_id: str,
        update_key: str,
        *,
        max_revision: int | None = None,
    ) -> int:
        """Dismiss stale queued ``update_or_create`` retries older than ``max_revision``."""
        now = _iso_now()
        async with self._transaction() as conn:
            if max_revision is not None:
                cur = await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dismissed', next_retry_at = NULL,
                        last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                        updated_at = ?
                    WHERE destination_id = ? AND update_key = ?
                      AND status = 'pending' AND revision < ?
                    """,
                    (now, destination_id, update_key, int(max_revision)),
                )
            else:
                cur = await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dismissed', next_retry_at = NULL,
                        last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                        updated_at = ?
                    WHERE destination_id = ? AND update_key = ? AND status = 'pending'
                    """,
                    (now, destination_id, update_key),
                )
            return int(cur.rowcount or 0)

    async def get_delivery_outbox_item(self, delivery_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM delivery_outbox WHERE delivery_id = ?",
            (delivery_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_delivery_safe(row) if row is not None else None

    async def list_delivery_outbox(
        self,
        *,
        statuses: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            query = f"""
                SELECT * FROM delivery_outbox
                WHERE status IN ({placeholders})
                ORDER BY CASE status
                    WHEN 'uncertain' THEN 0
                    WHEN 'dead_letter' THEN 1
                    WHEN 'pending' THEN 2
                    ELSE 3
                END,
                updated_at DESC
                LIMIT ?
            """
            params: tuple[Any, ...] = (*statuses, limit)
        else:
            query = """
                SELECT * FROM delivery_outbox
                ORDER BY CASE status
                    WHEN 'uncertain' THEN 0
                    WHEN 'dead_letter' THEN 1
                    WHEN 'pending' THEN 2
                    ELSE 3
                END,
                updated_at DESC
                LIMIT ?
            """
            params = (limit,)
        async with conn.execute(query, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_delivery_safe(r) for r in rows]

    async def fetch_due_deliveries(
        self, *, now_iso: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        cutoff = now_iso or _iso_now()
        async with conn.execute(
            """
            SELECT * FROM delivery_outbox
            WHERE status = 'pending' AND next_retry_at IS NOT NULL AND next_retry_at <= ?
            ORDER BY next_retry_at ASC, revision ASC
            LIMIT ?
            """,
            (cutoff, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_delivery_safe(r) for r in rows]

    async def claim_due_deliveries(
        self,
        *,
        now_iso: str | None = None,
        limit: int = 20,
        lease_owner: str | None = None,
        lease_seconds: float = 300.0,
    ) -> list[dict[str, Any]]:
        """Atomically claim due pending deliveries with lease fencing, quarantining corrupt rows."""
        now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(UTC)
        cutoff = now_iso or now_dt.isoformat()
        now = _iso_now()
        owner = lease_owner or self.worker_id
        lease_until = (now_dt + timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat()
        async with self._transaction() as conn:
            async with conn.execute(
                """
                SELECT * FROM delivery_outbox
                WHERE status = 'pending' AND next_retry_at IS NOT NULL AND next_retry_at <= ?
                ORDER BY next_retry_at ASC, revision ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return []

            healthy_ids: list[str] = []
            healthy_items: list[dict[str, Any]] = []
            for row in rows:
                did = str(row["delivery_id"])
                try:
                    item = self._row_to_delivery(row)
                except Exception as exc:
                    err = f"Corrupt outbox record quarantined: {exc}"
                    logger.warning("Quarantining corrupt delivery_outbox row %s: %s", did, exc)
                    await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'dead_letter', next_retry_at = NULL,
                            lease_owner = NULL, lease_until = NULL,
                            last_error = ?, updated_at = ?
                        WHERE delivery_id = ? AND status = 'pending'
                        """,
                        (err, now, did),
                    )
                    continue
                healthy_ids.append(did)
                item["status"] = "processing"
                item["lease_owner"] = owner
                item["lease_generation"] = int(item.get("lease_generation") or 0) + 1
                item["lease_until"] = lease_until
                item["updated_at"] = now
                healthy_items.append(item)

            if healthy_ids:
                placeholders = ", ".join("?" for _ in healthy_ids)
                await conn.execute(
                    f"""
                    UPDATE delivery_outbox
                    SET status = 'processing',
                        lease_owner = ?,
                        lease_generation = lease_generation + 1,
                        lease_until = ?,
                        sending_started_at = NULL,
                        updated_at = ?
                    WHERE delivery_id IN ({placeholders}) AND status = 'pending'
                    """,
                    (owner, lease_until, now, *healthy_ids),
                )
            return healthy_items

    async def claim_delivery_for_retry(
        self,
        delivery_id: str,
        *,
        lease_owner: str | None = None,
        lease_seconds: float = 300.0,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Atomically claim one pending or dead-letter delivery for manual retry.

        Returns ``(item, previous_status)``. If the item does not exist returns ``(None, None)``.
        If already delivered, dismissed, corrupt, or currently processing returns ``(item, None)``.
        """
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        owner = lease_owner or self.worker_id
        lease_until = (now_dt + timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat()
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT * FROM delivery_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None, None
            try:
                item = self._row_to_delivery(row)
            except Exception as exc:
                err = f"Corrupt outbox record quarantined: {exc}"
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dead_letter', next_retry_at = NULL,
                        lease_owner = NULL, lease_until = NULL,
                        last_error = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (err, now, delivery_id),
                )
                safe_item = self._row_to_delivery_safe(row)
                safe_item["status"] = "dead_letter"
                safe_item["last_error"] = err
                return safe_item, None

            prev_status = str(item["status"])
            if prev_status not in ("pending", "dead_letter", "uncertain"):
                return item, None
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = 'processing',
                    lease_owner = ?,
                    lease_generation = lease_generation + 1,
                    lease_until = ?,
                    sending_started_at = NULL,
                    updated_at = ?
                WHERE delivery_id = ? AND status = ?
                """,
                (owner, lease_until, now, delivery_id, prev_status),
            )
            if (cur.rowcount or 0) == 0:
                return item, None
            item["status"] = "processing"
            item["lease_owner"] = owner
            item["lease_generation"] = int(item.get("lease_generation") or 0) + 1
            item["lease_until"] = lease_until
            item["updated_at"] = now
            return item, prev_status

    async def renew_delivery_lease(
        self,
        delivery_id: str,
        *,
        lease_owner: str,
        lease_generation: int,
        lease_seconds: float = 300.0,
    ) -> bool:
        """Extend an active delivery lease conditionally on matching owner and generation."""
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        lease_until = (now_dt + timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat()
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET lease_until = ?, updated_at = ?
                WHERE delivery_id = ? AND status = 'processing'
                  AND lease_owner = ? AND lease_generation = ?
                """,
                (lease_until, now, delivery_id, lease_owner, int(lease_generation)),
            )
            return (cur.rowcount or 0) > 0

    async def mark_delivery_sending(
        self,
        delivery_id: str,
        *,
        lease_owner: str,
        lease_generation: int,
    ) -> bool:
        """Record that an active outbox lease is entering external sink dispatch."""
        now = _iso_now()
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET sending_started_at = ?, updated_at = ?
                WHERE delivery_id = ? AND status = 'processing'
                  AND lease_owner = ? AND lease_generation = ?
                """,
                (now, now, delivery_id, lease_owner, int(lease_generation)),
            )
            return (cur.rowcount or 0) > 0

    async def mark_delivery_delivered(
        self,
        delivery_id: str,
        *,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        now = _iso_now()
        where = "WHERE delivery_id = ? AND status = 'processing'"
        params: list[Any] = [now, delivery_id]
        if lease_generation is not None:
            where += " AND lease_generation = ?"
            params.append(int(lease_generation))
        if lease_owner is not None:
            where += " AND lease_owner = ?"
            params.append(lease_owner)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = 'delivered', next_retry_at = NULL, last_error = NULL,
                    lease_owner = NULL, lease_until = NULL, sending_started_at = NULL,
                    updated_at = ?
                {where}
                """,
                tuple(params),
            )
            return (cur.rowcount or 0) > 0

    async def mark_delivery_retry_failed(
        self,
        delivery_id: str,
        *,
        error: str,
        attempts: int,
        next_retry_at: str | None,
        dead_letter: bool,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        now = _iso_now()
        status = "dead_letter" if dead_letter else "pending"
        retry_ts = None if dead_letter else next_retry_at
        where = "WHERE delivery_id = ? AND status = 'processing'"
        params: list[Any] = [status, int(attempts), retry_ts, error, now, delivery_id]
        if lease_generation is not None:
            where += " AND lease_generation = ?"
            params.append(int(lease_generation))
        if lease_owner is not None:
            where += " AND lease_owner = ?"
            params.append(lease_owner)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = ?, attempts = ?, next_retry_at = ?, last_error = ?,
                    lease_owner = NULL, lease_until = NULL, sending_started_at = NULL,
                    updated_at = ?
                {where}
                """,
                tuple(params),
            )
            return (cur.rowcount or 0) > 0

    async def mark_delivery_uncertain(
        self,
        delivery_id: str,
        *,
        error: str,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        """Record an interrupted in-flight delivery as ``uncertain`` requiring inspection."""
        now = _iso_now()
        where = "WHERE delivery_id = ? AND status = 'processing'"
        params: list[Any] = [error, now, delivery_id]
        if lease_generation is not None:
            where += " AND lease_generation = ?"
            params.append(int(lease_generation))
        if lease_owner is not None:
            where += " AND lease_owner = ?"
            params.append(lease_owner)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = 'uncertain', next_retry_at = NULL, last_error = ?,
                    lease_owner = NULL, lease_until = NULL, sending_started_at = NULL,
                    updated_at = ?
                {where}
                """,
                tuple(params),
            )
            return (cur.rowcount or 0) > 0

    async def dismiss_delivery(
        self,
        delivery_id: str,
        *,
        reason: str | None = None,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        now = _iso_now()
        where = (
            "WHERE delivery_id = ? "
            "AND status IN ('pending', 'dead_letter', 'processing', 'uncertain')"
        )
        if reason is not None:
            set_clause = (
                "SET status = 'dismissed', next_retry_at = NULL, "
                "last_error = ?, lease_owner = NULL, lease_until = NULL, updated_at = ?"
            )
            params: list[Any] = [reason, now, delivery_id]
        else:
            set_clause = (
                "SET status = 'dismissed', next_retry_at = NULL, "
                "lease_owner = NULL, lease_until = NULL, updated_at = ?"
            )
            params = [now, delivery_id]
        if lease_generation is not None:
            where += " AND lease_generation = ?"
            params.append(int(lease_generation))
        if lease_owner is not None:
            where += " AND lease_owner = ?"
            params.append(lease_owner)
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"UPDATE delivery_outbox {set_clause} {where}",
                tuple(params),
            )
            return (cur.rowcount or 0) > 0

    async def count_delivery_outbox(self) -> dict[str, int]:
        conn = self._require_conn()
        counts = {"pending": 0, "dead_letter": 0, "uncertain": 0}
        async with conn.execute(
            """
            SELECT status, COUNT(*) AS cnt FROM delivery_outbox
            WHERE status IN ('pending', 'dead_letter', 'uncertain')
            GROUP BY status
            """
        ) as cur:
            for row in await cur.fetchall():
                counts[str(row["status"])] = int(row["cnt"])
        return counts

    async def recover_stale_processing_deliveries(
        self,
        *,
        stale_after_seconds: float = 300.0,
        now_iso: str | None = None,
        active_delivery_ids: Collection[str] | None = None,
    ) -> int:
        """Recover outbox deliveries stranded in 'processing' past their lease window.

        - Actively executing deliveries supplied in ``active_delivery_ids`` are never reclaimed.
        - Rows whose derived outbox idempotency key is already ``accepted`` reconcile directly
          to ``delivered`` without re-sending.
        - Rows that entered external sending (``sending_started_at IS NOT NULL``) transition to
          ``uncertain`` instead of blindly re-queuing to ``pending``.
        - Rows that expired before entering external sending re-queue to ``pending``.
        - All transitioned rows advance ``lease_generation`` so stale holders cannot finalize them.
        """
        now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(UTC)
        now = now_dt.isoformat()
        cutoff = (now_dt - timedelta(seconds=max(1.0, float(stale_after_seconds)))).isoformat()
        active_ids = [str(did) for did in (active_delivery_ids or ()) if did]
        exclusion = ""
        select_params: list[Any] = [now, cutoff]
        if active_ids:
            placeholders = ", ".join("?" for _ in active_ids)
            exclusion = f" AND delivery_id NOT IN ({placeholders})"
            select_params.extend(active_ids)

        async with self._transaction() as conn:
            async with conn.execute(
                f"""
                SELECT delivery_id, destination_id, message_json, sending_started_at
                FROM delivery_outbox
                WHERE status = 'processing'
                  AND ((lease_until IS NOT NULL AND lease_until <= ?) OR updated_at <= ?)
                  {exclusion}
                """,
                tuple(select_params),
            ) as cur:
                stale_rows = await cur.fetchall()
            if not stale_rows:
                return 0

            transitioned = 0
            for srow in stale_rows:
                did = str(srow["delivery_id"])
                dest_id = str(srow["destination_id"])
                sending_started = srow["sending_started_at"]

                candidate_keys = [f"outbox:{did}"]
                try:
                    parsed_msg = json.loads(srow["message_json"])
                    if isinstance(parsed_msg, dict) and parsed_msg.get("idempotency_key"):
                        candidate_keys.insert(0, str(parsed_msg["idempotency_key"]))
                except Exception:
                    pass

                idem_state: str | None = None
                for key in candidate_keys:
                    async with conn.execute(
                        """
                        SELECT state FROM delivery_idempotency
                        WHERE destination_id = ? AND idempotency_key = ?
                        """,
                        (dest_id, key),
                    ) as icur:
                        irow = await icur.fetchone()
                    if irow is not None:
                        idem_state = str(irow["state"])
                        break

                if idem_state == "accepted":
                    cur = await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'delivered',
                            next_retry_at = NULL,
                            last_error = NULL,
                            lease_owner = NULL,
                            lease_generation = lease_generation + 1,
                            lease_until = NULL,
                            sending_started_at = NULL,
                            updated_at = ?
                        WHERE delivery_id = ? AND status = 'processing'
                        """,
                        (now, did),
                    )
                elif sending_started is not None or idem_state in ("sending", "uncertain"):
                    cur = await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'uncertain',
                            next_retry_at = NULL,
                            last_error = COALESCE(last_error, '')
                                || ' [lease expired after send started; outcome uncertain]',
                            lease_owner = NULL,
                            lease_generation = lease_generation + 1,
                            lease_until = NULL,
                            sending_started_at = NULL,
                            updated_at = ?
                        WHERE delivery_id = ? AND status = 'processing'
                        """,
                        (now, did),
                    )
                else:
                    cur = await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'pending',
                            next_retry_at = COALESCE(next_retry_at, ?),
                            lease_owner = NULL,
                            lease_generation = lease_generation + 1,
                            lease_until = NULL,
                            sending_started_at = NULL,
                            updated_at = ?
                        WHERE delivery_id = ? AND status = 'processing'
                        """,
                        (now, now, did),
                    )
                transitioned += int(cur.rowcount or 0)
            return transitioned

    async def purge_finished_deliveries(self, keep_recent: int = 100) -> int:
        async with self._transaction() as conn:
            cur = await conn.execute(
                """
                DELETE FROM delivery_outbox
                WHERE status IN ('delivered', 'dismissed')
                  AND delivery_id NOT IN (
                      SELECT delivery_id FROM delivery_outbox
                      WHERE status IN ('delivered', 'dismissed')
                      ORDER BY updated_at DESC
                      LIMIT ?
                  )
                """,
                (keep_recent,),
            )
            return int(cur.rowcount or 0)

    async def prune_old_records(
        self,
        *,
        run_history_keep: int = 2000,
        seen_events_max_age_days: int = 30,
        outbox_keep_recent: int = 200,
    ) -> dict[str, int]:
        """Bounded retention sweep for sessions, run history, seen events, and finished outbox."""
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        seen_cutoff = (now_dt - timedelta(days=max(1, int(seen_events_max_age_days)))).isoformat()
        async with self._transaction() as conn:
            cur_sess = await conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            cur_runs = await conn.execute(
                """
                DELETE FROM run_history
                WHERE run_id NOT IN (
                    SELECT run_id FROM run_history
                    ORDER BY created_at DESC
                    LIMIT ?
                )
                """,
                (max(100, int(run_history_keep)),),
            )
            cur_seen = await conn.execute(
                "DELETE FROM seen_events WHERE seen_at <= ?",
                (seen_cutoff,),
            )
            await conn.execute(
                "DELETE FROM delivery_idempotency WHERE state = 'accepted' AND updated_at <= ?",
                (seen_cutoff,),
            )
            cur_outbox = await conn.execute(
                """
                DELETE FROM delivery_outbox
                WHERE status IN ('delivered', 'dismissed')
                  AND delivery_id NOT IN (
                      SELECT delivery_id FROM delivery_outbox
                      WHERE status IN ('delivered', 'dismissed')
                      ORDER BY updated_at DESC
                      LIMIT ?
                  )
                """,
                (max(20, int(outbox_keep_recent)),),
            )
            return {
                "sessions": int(cur_sess.rowcount or 0),
                "run_history": int(cur_runs.rowcount or 0),
                "seen_events": int(cur_seen.rowcount or 0),
                "delivery_outbox": int(cur_outbox.rowcount or 0),
            }
