"""Async SQLite persistence store (checkpoints, buffers, messages, history)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Collection, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from .state_auth import AuthStateMixin
from .state_outbox import (
    BatchAlreadyConsumedError,
    OutboxStateMixin,
    _max_iso_ts,
    is_non_retryable_delivery,
    validate_external_message_id,
)

__all__ = [
    "BatchAlreadyConsumedError",
    "StateStore",
    "_iso_now",
    "_max_iso_ts",
    "_run_cleanup_shielded",
    "is_non_retryable_delivery",
    "validate_external_message_id",
]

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
    binding_fingerprint TEXT NOT NULL DEFAULT '',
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
    campaign_id TEXT,
    targets_json TEXT,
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
    campaign_id TEXT,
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
    idempotency_key TEXT,
    claim_version INTEGER NOT NULL DEFAULT 0,
    seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- A Retry-After applies even after the payload that received it is terminal or purged.
CREATE TABLE IF NOT EXISTS delivery_rate_limits (
    destination_id TEXT NOT NULL,
    update_key TEXT NOT NULL,
    until_at TEXT NOT NULL,
    PRIMARY KEY (destination_id, update_key)
);

CREATE TABLE IF NOT EXISTS outbox_sequence (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_seq INTEGER NOT NULL DEFAULT 1
);

-- Compact retention store for accepted/superseded explicit idempotency keys,
-- independent of finished delivery_outbox history pruning.
CREATE TABLE IF NOT EXISTS accepted_idempotency_keys (
    destination_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    delivery_id TEXT,
    status TEXT NOT NULL DEFAULT 'delivered',
    accepted_at TEXT NOT NULL,
    PRIMARY KEY (destination_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_accepted_idem_time
    ON accepted_idempotency_keys (accepted_at);

CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- Legacy (pre-Wave-7) idempotency records; read-only compatibility for accepted keys.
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



async def _run_cleanup_shielded(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run transaction cleanup to completion even if the caller task is cancelled again."""
    task = asyncio.create_task(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    # Retrieve any non-cancellation exception so it is not silently dropped
    with contextlib.suppress(BaseException):
        return task.result()
    return None



def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore(AuthStateMixin, OutboxStateMixin):
    """Lightweight SQLite persistence backed by aiosqlite in WAL mode."""

    @staticmethod
    def _now() -> str:
        return _iso_now()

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
            if "campaign_id" not in cols:
                await conn.execute("ALTER TABLE run_history ADD COLUMN campaign_id TEXT")
            if "targets_json" not in cols:
                await conn.execute("ALTER TABLE run_history ADD COLUMN targets_json TEXT")

            async with conn.execute("PRAGMA table_info(event_buffer)") as cur:
                eb_cols = {row["name"] for row in await cur.fetchall()}
            if "binding_fingerprint" not in eb_cols:
                await conn.execute(
                    "ALTER TABLE event_buffer "
                    "ADD COLUMN binding_fingerprint TEXT NOT NULL DEFAULT ''"
                )

            async with conn.execute("PRAGMA table_info(delivery_outbox)") as cur:
                outbox_cols = {row["name"] for row in await cur.fetchall()}
            if "campaign_id" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN campaign_id TEXT")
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
            if "idempotency_key" not in outbox_cols:
                await conn.execute("ALTER TABLE delivery_outbox ADD COLUMN idempotency_key TEXT")
            if "claim_version" not in outbox_cols:
                await conn.execute(
                    "ALTER TABLE delivery_outbox "
                    "ADD COLUMN claim_version INTEGER NOT NULL DEFAULT 0"
                )
            if "seq" not in outbox_cols:
                await conn.execute(
                    "ALTER TABLE delivery_outbox ADD COLUMN seq INTEGER NOT NULL DEFAULT 0"
                )

            await self._migrate_legacy_outbox_in_tx(conn)
            await self._coalesce_update_keys_in_tx(conn)
            async with conn.execute(
                """
                SELECT delivery_id, message_json FROM delivery_outbox
                WHERE status = 'dead_letter'
                  AND max_attempts = 1
                  AND message_json LIKE '%"Template budget exceeded"%'
                """
            ) as cur:
                legacy_dl_rows = await cur.fetchall()
            for dl_row in legacy_dl_rows:
                try:
                    dl_msg = json.loads(dl_row["message_json"])
                except Exception:
                    continue
                if (
                    isinstance(dl_msg, dict)
                    and dl_msg.get("title") == "Template budget exceeded"
                    and set(dl_msg.keys()) <= {"title", "description"}
                ):
                    dl_msg["extensions"] = {
                        "non_retryable": True,
                        "reason": "template_budget_exceeded",
                    }
                    await conn.execute(
                        "UPDATE delivery_outbox SET message_json = ? WHERE delivery_id = ?",
                        (json.dumps(dl_msg), dl_row["delivery_id"]),
                    )
            await conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_pending_update
                ON delivery_outbox(destination_id, update_key)
                WHERE status = 'pending' AND update_key IS NOT NULL AND update_key != ''
                """
            )
            await conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_idempotency
                ON delivery_outbox(destination_id, idempotency_key)
                WHERE idempotency_key IS NOT NULL
                """
            )
            await conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_delivery_outbox_key_status_seq
                ON delivery_outbox(destination_id, update_key, status, seq)
                """
            )

    @staticmethod
    async def _next_outbox_seq_in_tx(conn: aiosqlite.Connection) -> int:
        """Allocate a strictly monotonic sequence number for outbox intent ordering."""
        await conn.execute(
            "INSERT OR IGNORE INTO outbox_sequence (id, next_seq) VALUES (1, 1)"
        )
        async with conn.execute("SELECT next_seq FROM outbox_sequence WHERE id = 1") as cur:
            row = await cur.fetchone()
            seq = int(row["next_seq"]) if row is not None else 1
        await conn.execute("UPDATE outbox_sequence SET next_seq = ? WHERE id = 1", (seq + 1,))
        return seq

    @staticmethod
    async def _record_idempotency_outcome_in_tx(
        conn: aiosqlite.Connection,
        destination_id: str,
        idempotency_key: str | None,
        delivery_id: str | None,
        status: str,
        now: str,
    ) -> None:
        key = str(idempotency_key or "").strip()
        if not key:
            return
        await conn.execute(
            """
            INSERT INTO accepted_idempotency_keys (
                destination_id, idempotency_key, delivery_id, status, accepted_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(destination_id, idempotency_key) DO UPDATE SET
                delivery_id = COALESCE(excluded.delivery_id, accepted_idempotency_keys.delivery_id),
                status = CASE
                    WHEN accepted_idempotency_keys.status = 'delivered' THEN 'delivered'
                    ELSE excluded.status
                END,
                accepted_at = excluded.accepted_at
            """,
            (destination_id, key, delivery_id, status, now),
        )

    @classmethod
    async def _migrate_legacy_outbox_in_tx(cls, conn: aiosqlite.Connection) -> None:
        """Backfill monotonic ordering and run one-time Wave 5/6 compatibility reconciliation."""
        now = _iso_now()
        # 1) Backfill update_key from message_json where missing (always safe & idempotent).
        async with conn.execute(
            """
            SELECT delivery_id, message_json FROM delivery_outbox
            WHERE (update_key IS NULL OR update_key = '')
              AND message_json LIKE '%update_or_create%'
            """
        ) as cur:
            missing_uk = await cur.fetchall()
        for mrow in missing_uk:
            try:
                parsed = json.loads(mrow["message_json"])
            except Exception:
                continue
            if (
                isinstance(parsed, dict)
                and parsed.get("post_mode") == "update_or_create"
                and parsed.get("update_key")
            ):
                await conn.execute(
                    "UPDATE delivery_outbox SET update_key = ? WHERE delivery_id = ?",
                    (str(parsed["update_key"]).strip(), mrow["delivery_id"]),
                )

        # 2) Assign monotonic seq to any legacy rows still at seq = 0.
        async with conn.execute(
            """
            SELECT delivery_id FROM delivery_outbox
            WHERE seq = 0 ORDER BY created_at ASC, rowid ASC
            """
        ) as cur:
            unsequenced = await cur.fetchall()
        if unsequenced:
            await conn.execute(
                "INSERT OR IGNORE INTO outbox_sequence (id, next_seq) VALUES (1, 1)"
            )
            async with conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM delivery_outbox"
            ) as cur:
                max_row = await cur.fetchone()
                max_existing = int(max_row["max_seq"]) if max_row else 0
            async with conn.execute("SELECT next_seq FROM outbox_sequence WHERE id = 1") as cur:
                seq_row = await cur.fetchone()
                next_seq = max(int(seq_row["next_seq"]) if seq_row else 1, max_existing + 1)
            for urow in unsequenced:
                await conn.execute(
                    "UPDATE delivery_outbox SET seq = ? WHERE delivery_id = ?",
                    (next_seq, urow["delivery_id"]),
                )
                next_seq += 1
            await conn.execute("UPDATE outbox_sequence SET next_seq = ? WHERE id = 1", (next_seq,))

        # 3) One-time Wave 5/6 compatibility migration: import accepted keys, backfill
        #    historical idempotency keys, reconcile already-accepted rows and superseded
        #    historical revisions, and resolve duplicate identities before unique indexes.
        async with conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = 'wave7_legacy_reconcile'"
        ) as cur:
            already_done = await cur.fetchone() is not None
        if already_done:
            # Wave 8 may have migrated an incorrect key left by Wave 7 coalescing.
            await cls._repair_outbox_identities_in_tx(conn, now)
            return

        # 3a) Import legacy accepted keys from delivery_idempotency and seen_events.
        async with conn.execute(
            """
            SELECT destination_id, idempotency_key, updated_at FROM delivery_idempotency
            WHERE state = 'accepted'
            """
        ) as cur:
            for lrow in await cur.fetchall():
                await cls._record_idempotency_outcome_in_tx(
                    conn,
                    str(lrow["destination_id"]),
                    str(lrow["idempotency_key"]),
                    None,
                    "delivered",
                    str(lrow["updated_at"] or now),
                )
        async with conn.execute(
            """
            SELECT owner_id, event_id, seen_at FROM seen_events
            WHERE owner_id LIKE 'idempotency:%'
            """
        ) as cur:
            for srow in await cur.fetchall():
                dest = str(srow["owner_id"])[len("idempotency:") :]
                if dest:
                    await cls._record_idempotency_outcome_in_tx(
                        conn,
                        dest,
                        str(srow["event_id"]),
                        None,
                        "delivered",
                        str(srow["seen_at"] or now),
                    )

        await cls._repair_outbox_identities_in_tx(conn, now)

        # 3c) Reconcile pending/dead_letter rows against already-accepted legacy keys.
        async with conn.execute(
            """
            SELECT delivery_id, destination_id, idempotency_key FROM delivery_outbox
            WHERE status IN ('pending', 'dead_letter')
            """
        ) as cur:
            queued_rows = await cur.fetchall()
        for qrow in queued_rows:
            did = str(qrow["delivery_id"])
            dest_id = str(qrow["destination_id"])
            idem = str(qrow["idempotency_key"] or "").strip() or None
            keys_to_check = [k for k in (idem, f"outbox:{did}") if k]
            accepted = False
            for key in keys_to_check:
                async with conn.execute(
                    """
                    SELECT 1 FROM accepted_idempotency_keys
                    WHERE destination_id = ? AND idempotency_key = ? AND status = 'delivered'
                    """,
                    (dest_id, key),
                ) as acur:
                    if await acur.fetchone() is not None:
                        accepted = True
                        break
            if accepted:
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'delivered', next_retry_at = NULL, last_error = NULL,
                        updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (now, did),
                )
                if idem:
                    await cls._record_idempotency_outcome_in_tx(
                        conn, dest_id, idem, did, "delivered", now
                    )

        # 3d) Dismiss historical pending/dead_letter rows superseded by Wave 5/6 accepted revision.
        async with conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'delivery_revisions'"
        ) as cur:
            has_revisions = await cur.fetchone() is not None
        if has_revisions:
            async with conn.execute("PRAGMA table_info(delivery_revisions)") as cur:
                rev_cols = {row["name"] for row in await cur.fetchall()}
            if "accepted_revision" in rev_cols:
                async with conn.execute(
                    """
                    SELECT o.delivery_id, o.destination_id, o.idempotency_key
                    FROM delivery_outbox AS o
                    JOIN delivery_revisions AS r
                      ON r.destination_id = o.destination_id AND r.update_key = o.update_key
                    WHERE o.status IN ('pending', 'dead_letter')
                      AND o.update_key IS NOT NULL AND o.update_key != ''
                      AND o.revision > 0
                      AND r.accepted_revision > 0
                      AND o.revision <= r.accepted_revision
                    """
                ) as cur:
                    stale_rev_rows = await cur.fetchall()
                for srow in stale_rev_rows:
                    await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'dismissed', next_retry_at = NULL,
                            last_error = COALESCE(last_error, '')
                                || ' [superseded by previously accepted revision]',
                            updated_at = ?
                        WHERE delivery_id = ?
                        """,
                        (now, srow["delivery_id"]),
                    )
                    if srow["idempotency_key"]:
                        await cls._record_idempotency_outcome_in_tx(
                            conn,
                            str(srow["destination_id"]),
                            str(srow["idempotency_key"]),
                            str(srow["delivery_id"]),
                            "dismissed",
                            now,
                        )

        await conn.execute(
            "INSERT INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
            ("wave7_legacy_reconcile", now),
        )

    @classmethod
    async def _repair_outbox_identities_in_tx(
        cls, conn: aiosqlite.Connection, now: str
    ) -> None:
        """Assign each historical payload its own identity under the existing unique index."""
        migration = "wave8_outbox_identities"
        async with conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = ?", (migration,)
        ) as cur:
            if await cur.fetchone() is not None:
                return

        # Read first. Wave 7 may already enforce uniqueness, including for a losing row.
        # Release old assignments in the same transaction before assigning any winners.
        async with conn.execute(
            """
            SELECT delivery_id, destination_id, message_json, status, idempotency_key
            FROM delivery_outbox ORDER BY seq DESC, rowid DESC
            """
        ) as cur:
            rows = await cur.fetchall()
        await conn.execute(
            "UPDATE delivery_outbox SET idempotency_key = NULL WHERE idempotency_key IS NOT NULL"
        )
        groups: dict[tuple[str, str], list[aiosqlite.Row]] = {}
        for row in rows:
            dest = row["destination_id"]
            stored = str(row["idempotency_key"] or "").strip()
            key = stored
            with contextlib.suppress(ValueError, TypeError):
                message = json.loads(row["message_json"])
                if isinstance(message, dict) and "idempotency_key" in message:
                    key = str(message["idempotency_key"] or "").strip()
            if stored and stored != key:
                # An earlier migration could attribute the payload's acceptance to the
                # displaced key. Correct only evidence belonging to this exact row.
                await conn.execute(
                    """
                    DELETE FROM accepted_idempotency_keys
                    WHERE destination_id = ? AND idempotency_key = ? AND delivery_id = ?
                    """,
                    (dest, stored, row["delivery_id"]),
                )
                await cls._record_idempotency_outcome_in_tx(
                    conn, dest, stored, row["delivery_id"], "dismissed", now
                )
            if key:
                groups.setdefault((dest, key), []).append(row)

        rank = {
            "delivered": 0,
            "uncertain": 1,
            "processing": 2,
            "pending": 3,
            "dead_letter": 4,
            "dismissed": 5,
        }
        for (dest, key), group in groups.items():
            # Rows are already newest first, so a tie retains the latest intent.
            winner = min(group, key=lambda r: rank.get(r["status"], 6))
            await conn.execute(
                "UPDATE delivery_outbox SET idempotency_key = ? WHERE delivery_id = ?",
                (key, winner["delivery_id"]),
            )
            if winner["status"] in ("delivered", "dismissed"):
                await cls._record_idempotency_outcome_in_tx(
                    conn, dest, key, winner["delivery_id"], winner["status"], now
                )
            for other in group:
                if other is winner or other["status"] not in ("pending", "dead_letter"):
                    continue
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dismissed', next_retry_at = NULL,
                        last_error = COALESCE(last_error, '') || ' [duplicate idempotency key]',
                        updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (now, other["delivery_id"]),
                )
        await conn.execute(
            "INSERT INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
            (migration, now),
        )

    @staticmethod
    async def _legacy_revision_superseded(conn: aiosqlite.Connection, row: aiosqlite.Row) -> bool:
        """Check pre-outbox acceptance only when an inherited lease has expired."""
        if row["claim_version"] >= 7 or row["revision"] <= 0 or not row["update_key"]:
            return False
        async with conn.execute("PRAGMA table_info(delivery_revisions)") as cur:
            if not any(col["name"] == "accepted_revision" for col in await cur.fetchall()):
                return False
        async with conn.execute(
            """
            SELECT 1 FROM delivery_revisions
            WHERE destination_id = ? AND update_key = ? AND accepted_revision >= ?
            """,
            (row["destination_id"], row["update_key"], row["revision"]),
        ) as cur:
            return await cur.fetchone() is not None

    @classmethod
    async def _coalesce_update_keys_in_tx(cls, conn: aiosqlite.Connection) -> None:
        """Ensure at most one live row per ``(destination_id, update_key)``: newest content wins."""
        async with conn.execute(
            """
            SELECT delivery_id, destination_id, update_key, status, idempotency_key
            FROM delivery_outbox
            WHERE update_key IS NOT NULL AND update_key != '' AND status != 'dismissed'
            ORDER BY destination_id, update_key, seq DESC, created_at DESC, rowid DESC
            """
        ) as cur:
            rows = await cur.fetchall()
        seen_groups: set[tuple[str, str]] = set()
        now = _iso_now()
        for row in rows:
            group = (str(row["destination_id"]), str(row["update_key"]))
            if group not in seen_groups:
                seen_groups.add(group)  # newest row of the group is kept as-is
                continue
            if row["status"] in ("pending", "dead_letter"):
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dismissed', next_retry_at = NULL,
                        last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                        updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (now, row["delivery_id"]),
                )
                if row["idempotency_key"]:
                    await cls._record_idempotency_outcome_in_tx(
                        conn,
                        str(row["destination_id"]),
                        str(row["idempotency_key"]),
                        str(row["delivery_id"]),
                        "dismissed",
                        now,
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

    async def buffer_event(
        self, route_id: str, event_json: str, *, binding_fingerprint: str = ""
    ) -> int:
        async with self._transaction() as conn:
            async with conn.execute(
                "INSERT INTO event_buffer (route_id, event_json, binding_fingerprint, created_at) "
                "VALUES (?, ?, ?, ?)",
                (route_id, event_json, binding_fingerprint, _iso_now()),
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

    async def peek_buffered_events_with_meta(
        self,
        route_id: str,
        *,
        limit: int | None = None,
        after_id: int = 0,
        max_id: int | None = None,
    ) -> list[tuple[int, str, str]]:
        """Return ``(row_id, event_json, binding_fingerprint)`` pairs in FIFO order."""
        conn = self._require_conn()
        where = "WHERE route_id = ? AND id > ?"
        params: list[Any] = [route_id, int(after_id)]
        if max_id is not None:
            where += " AND id <= ?"
            params.append(int(max_id))
        sql = (
            f"SELECT id, event_json, binding_fingerprint FROM event_buffer "
            f"{where} ORDER BY id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        async with conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [
            (int(row["id"]), str(row["event_json"]), str(row["binding_fingerprint"] or ""))
            for row in rows
        ]

    async def max_buffered_event_id(self, route_id: str) -> int | None:
        """Return the highest currently buffered row ID for ``route_id``, or None if empty."""
        conn = self._require_conn()
        async with conn.execute(
            "SELECT MAX(id) AS max_id FROM event_buffer WHERE route_id = ?",
            (route_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None or row["max_id"] is None:
            return None
        return int(row["max_id"])

    async def delete_buffered_event_ids(self, route_id: str, row_ids: list[int]) -> int:
        """Delete specific buffered event rows by ID in bounded SQL chunks."""
        if not row_ids:
            return 0
        deleted = 0
        async with self._transaction() as conn:
            for start in range(0, len(row_ids), 500):
                chunk = row_ids[start : start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                cur = await conn.execute(
                    f"DELETE FROM event_buffer WHERE route_id = ? AND id IN ({placeholders})",
                    (route_id, *chunk),
                )
                deleted += int(cur.rowcount or 0)
        return deleted

    async def clear_buffered_events(
        self, route_id: str, *, exclude_fingerprint: str | None = None
    ) -> int:
        """Delete buffered event rows for ``route_id`` (optionally keeping a new fingerprint)."""
        async with self._transaction() as conn:
            if exclude_fingerprint is not None:
                cur = await conn.execute(
                    "DELETE FROM event_buffer WHERE route_id = ? AND binding_fingerprint != ?",
                    (route_id, exclude_fingerprint),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM event_buffer WHERE route_id = ?",
                    (route_id,),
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
        campaign_id: str | None = None,
        targets: Collection[str] | None = None,
        created_at: str | None = None,
    ) -> None:
        targets_json = (
            json.dumps(sorted({str(t) for t in targets if t}))
            if targets is not None
            else None
        )
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO run_history
                    (run_id, route_id, campaign_id, targets_json, trigger_mode, status,
                     events_in, messages_out, duration_ms, error, triggered_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    route_id,
                    campaign_id,
                    targets_json,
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
        self,
        limit: int = 50,
        route_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if route_id is not None:
            clauses.append("route_id = ?")
            params.append(route_id)
        if campaign_id is not None:
            clauses.append("campaign_id = ?")
            params.append(campaign_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = f"SELECT * FROM run_history {where_sql} ORDER BY created_at DESC LIMIT ?"
        async with conn.execute(query, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(row) for row in rows]

    async def get_run_history_filtered(
        self,
        *,
        limit: int = 50,
        route_id: str | None = None,
        campaign_id: str | None = None,
        status: str | None = None,
        predicate: Callable[[dict[str, Any]], bool],
        page_size: int = 250,
    ) -> list[dict[str, Any]]:
        """Cursor-paginate ``run_history`` until *limit* rows satisfy *predicate*."""
        conn = self._require_conn()
        target_limit = max(1, int(limit))
        step = max(1, int(page_size))
        matched: list[dict[str, Any]] = []
        cursor_created: str | None = None
        cursor_rowid: int | None = None
        while len(matched) < target_limit:
            clauses: list[str] = []
            params: list[Any] = []
            if route_id is not None:
                clauses.append("route_id = ?")
                params.append(route_id)
            if campaign_id is not None:
                clauses.append("campaign_id = ?")
                params.append(campaign_id)
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if cursor_created is not None and cursor_rowid is not None:
                clauses.append("(created_at < ? OR (created_at = ? AND rowid < ?))")
                params.extend([cursor_created, cursor_created, cursor_rowid])
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(step)
            async with conn.execute(
                f"SELECT rowid AS _rowid, * FROM run_history {where_sql} "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                break
            for row in rows:
                cursor_created = str(row["created_at"])
                cursor_rowid = int(row["_rowid"])
                item = dict(row)
                item.pop("_rowid", None)
                if predicate(item):
                    matched.append(item)
                    if len(matched) >= target_limit:
                        break
            if len(rows) < step:
                break
        return matched[:target_limit]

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

    # --- Legacy idempotency compatibility (pre-Wave-7 accepted keys) ---

    @staticmethod
    async def _legacy_key_accepted_in_tx(
        conn: aiosqlite.Connection, destination_id: str, idempotency_key: str
    ) -> bool:
        """Return True if a pre-Wave-7 build recorded this key as externally accepted."""
        async with conn.execute(
            """
            SELECT 1 FROM delivery_idempotency
            WHERE destination_id = ? AND idempotency_key = ? AND state = 'accepted'
            """,
            (destination_id, idempotency_key),
        ) as cur:
            if await cur.fetchone() is not None:
                return True
        async with conn.execute(
            "SELECT 1 FROM seen_events WHERE owner_id = ? AND event_id = ?",
            (f"idempotency:{destination_id}", idempotency_key),
        ) as cur:
            return (await cur.fetchone()) is not None
