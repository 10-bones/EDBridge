"""Async SQLite persistence store (checkpoints, buffers, messages, history)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable, Collection, Coroutine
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


def is_non_retryable_delivery(item: dict[str, Any]) -> bool:
    """Return True if an outbox item is a diagnostic dead-letter that must never be resent."""
    if str(item.get("destination_id") or "") == "dead_letter:budget":
        return True
    msg = item.get("message")
    if isinstance(msg, dict):
        if msg.get("_non_retryable") is True:
            return True
        ext = msg.get("extensions")
        if isinstance(ext, dict) and ext.get("non_retryable") is True:
            return True
        if (
            msg.get("title") == "Template budget exceeded"
            and set(msg.keys()) <= {"title", "description"}
            and int(item.get("max_attempts") or 0) == 1
        ):
            return True
    return False


class BatchAlreadyConsumedError(RuntimeError):
    """Raised when a buffered batch's rows were already consumed by another flush."""


_EXTERNAL_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def validate_external_message_id(raw: Any) -> str | None:
    """Normalize and validate an optional single-segment external message ID."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("external_message_id must be a string")
    clean = raw.strip()
    if not clean:
        return None
    if clean in (".", "..") or not _EXTERNAL_MESSAGE_ID_RE.match(clean):
        raise ValueError(
            "external_message_id must be 1-128 characters using only letters, digits, "
            "'.', '_', ':', or '-' (and must not be '.' or '..')"
        )
    return clean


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


def _max_iso_ts(a: str | None, b: str | None) -> str | None:
    """Return the later of two ISO-8601 timestamps (tolerant of formatting differences)."""
    if not a:
        return b
    if not b:
        return a
    try:
        dt_a = datetime.fromisoformat(a)
        dt_b = datetime.fromisoformat(b)
        return a if dt_a >= dt_b else b
    except Exception:
        return max(a, b)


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

    # --- Delivery outbox: the single durable record of every outbound send ---
    #
    # Invariants (Wave 7):
    #   * Every external send is preceded by an outbox row; only claimed rows are sent.
    #   * At most one ``pending`` row exists per ``(destination_id, update_key)``; a newer
    #     update overwrites the pending payload (coalescing), so the newest content wins.
    #   * Rows sharing an update key are never sent concurrently (claim exclusion).
    #   * ``(destination_id, idempotency_key)`` is unique, so a keyed message is enqueued once.

    @staticmethod
    def _row_to_delivery(row: aiosqlite.Row) -> dict[str, Any]:
        keys = set(row.keys())
        raw_events = row["events_json"] if "events_json" in keys else None
        message = json.loads(row["message_json"])
        if not isinstance(message, dict):
            raise ValueError("delivery message_json must decode to a JSON object")
        events = json.loads(raw_events) if raw_events else []
        if not isinstance(events, list):
            raise ValueError("delivery events_json must decode to a JSON list")
        item = StateStore._row_meta(row)
        item["message"] = message
        item["events"] = events
        return item

    @staticmethod
    def _row_meta(row: aiosqlite.Row) -> dict[str, Any]:
        keys = set(row.keys())

        def _get(name: str, default: Any = None) -> Any:
            return row[name] if name in keys and row[name] is not None else default

        return {
            "delivery_id": row["delivery_id"],
            "route_id": row["route_id"],
            "campaign_id": row["campaign_id"] if "campaign_id" in keys else None,
            "destination_id": row["destination_id"],
            "message": {},
            "events": [],
            "update_key": _get("update_key"),
            "idempotency_key": _get("idempotency_key"),
            "status": row["status"],
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "next_retry_at": row["next_retry_at"],
            "last_error": row["last_error"],
            "lease_owner": _get("lease_owner"),
            "lease_generation": int(_get("lease_generation", 0)),
            "lease_until": _get("lease_until"),
            "sending_started_at": _get("sending_started_at"),
            "claim_version": int(_get("claim_version", 0)),
            "seq": int(_get("seq", 0)),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @classmethod
    def _row_to_delivery_safe(cls, row: aiosqlite.Row) -> dict[str, Any]:
        """Decode an outbox row without raising if stored JSON is corrupt."""
        try:
            return cls._row_to_delivery(row)
        except Exception as exc:
            item = cls._row_meta(row)
            item["message"] = {"_corrupt": True, "_error": str(exc)}
            item["last_error"] = row["last_error"] or f"Corrupt outbox record: {exc}"
            return item

    async def enqueue_outbound(
        self,
        entries: list[dict[str, Any]],
        *,
        consume_buffer: tuple[str, list[int]] | None = None,
    ) -> list[tuple[str | None, str]]:
        """Durably record outbound intents, consuming buffered inputs in the SAME transaction.

        Each entry: ``destination_id``, ``message`` (dict) and optionally ``route_id``,
        ``events``, ``error``, ``status`` (``pending``/``dead_letter``/``uncertain``),
        ``attempts``, ``max_attempts``, ``next_retry_at``, ``update_key``, ``delivery_id``.

        Returns ``(delivery_id, status)`` per entry. A keyed message that already exists
        returns the existing row; a key accepted by a pre-Wave-7 build returns
        ``(None, "delivered")``. If the transaction fails nothing is recorded or consumed.
        """
        now = _iso_now()
        out: list[tuple[str | None, str]] = []
        async with self._transaction() as conn:
            if consume_buffer and consume_buffer[1]:
                route_id, row_ids = consume_buffer
                unique_ids = list(dict.fromkeys(int(rid) for rid in row_ids))
                placeholders = ", ".join("?" for _ in unique_ids)
                cur = await conn.execute(
                    f"DELETE FROM event_buffer WHERE route_id = ? AND id IN ({placeholders})",
                    (route_id, *unique_ids),
                )
                if int(cur.rowcount or 0) != len(unique_ids):
                    raise BatchAlreadyConsumedError(
                        f"Buffered rows for route '{route_id}' were already consumed "
                        f"(expected {len(unique_ids)}, deleted {int(cur.rowcount or 0)})"
                    )
            encoded_events_cache: dict[int, str] = {}
            for entry in entries:
                out.append(
                    await self._enqueue_one_in_tx(
                        conn, entry, now, encoded_events_cache=encoded_events_cache
                    )
                )
        return out

    @staticmethod
    async def _rate_limit_in_tx(
        conn: aiosqlite.Connection, destination_id: str, update_key: str, now: str
    ) -> str | None:
        async with conn.execute(
            """
            SELECT until_at FROM delivery_rate_limits
            WHERE destination_id = ? AND update_key = ? AND until_at > ?
            """,
            (destination_id, update_key, now),
        ) as cur:
            row = await cur.fetchone()
            return row["until_at"] if row else None

    async def _enqueue_one_in_tx(
        self,
        conn: aiosqlite.Connection,
        entry: dict[str, Any],
        now: str,
        *,
        encoded_events_cache: dict[int, str] | None = None,
    ) -> tuple[str | None, str]:
        message: dict[str, Any] = entry["message"]
        dest = str(entry["destination_id"])
        idem = str(message.get("idempotency_key") or "").strip() or None
        update_key = entry.get("update_key")
        if update_key is None and message.get("post_mode") == "update_or_create":
            update_key = message.get("update_key")
        update_key = str(update_key).strip() if update_key else None
        status = str(entry.get("status") or "pending")
        next_retry = (entry.get("next_retry_at") or now) if status == "pending" else None
        message_json = json.dumps(message, default=str)
        events = entry.get("events")
        if events:
            cache_key = id(events)
            if encoded_events_cache is not None and cache_key in encoded_events_cache:
                events_json: str | None = encoded_events_cache[cache_key]
            else:
                events_json = json.dumps(events, default=str)
                if encoded_events_cache is not None:
                    encoded_events_cache[cache_key] = events_json
        else:
            events_json = None
        error = entry.get("error")

        if idem:
            async with conn.execute(
                """
                SELECT delivery_id, status FROM delivery_outbox
                WHERE destination_id = ? AND idempotency_key = ?
                """,
                (dest, idem),
            ) as cur:
                existing = await cur.fetchone()
            if existing is not None:
                return str(existing["delivery_id"]), str(existing["status"])
            async with conn.execute(
                """
                SELECT delivery_id, status FROM accepted_idempotency_keys
                WHERE destination_id = ? AND idempotency_key = ?
                """,
                (dest, idem),
            ) as cur:
                accepted_row = await cur.fetchone()
            if accepted_row is not None:
                return (
                    str(accepted_row["delivery_id"]) if accepted_row["delivery_id"] else None,
                    str(accepted_row["status"]),
                )
            if await self._legacy_key_accepted_in_tx(conn, dest, idem):
                return None, "delivered"

        if update_key and status == "pending":
            deadline = await self._rate_limit_in_tx(conn, dest, update_key, now)
            next_retry = _max_iso_ts(next_retry, deadline)
            async with conn.execute(
                """
                SELECT delivery_id, next_retry_at, idempotency_key FROM delivery_outbox
                WHERE destination_id = ? AND update_key = ? AND status = 'pending'
                """,
                (dest, update_key),
            ) as cur:
                pending = await cur.fetchone()
            if pending is not None:
                # Coalesce: newest payload wins with its own attempt budget and idempotency key,
                # while preserving any later (e.g. rate-limit) retry deadline and recording any
                # replaced idempotency key as superseded.
                new_seq = await self._next_outbox_seq_in_tx(conn)
                old_idem = str(pending["idempotency_key"] or "").strip() or None
                if old_idem and old_idem != idem:
                    await self._record_idempotency_outcome_in_tx(
                        conn, dest, old_idem, str(pending["delivery_id"]), "dismissed", now
                    )
                keep_retry = _max_iso_ts(pending["next_retry_at"], next_retry) or next_retry
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET route_id = ?, campaign_id = ?, message_json = ?, events_json = ?,
                        idempotency_key = ?, attempts = ?, max_attempts = ?,
                        last_error = ?, next_retry_at = ?, seq = ?,
                        created_at = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (
                        entry.get("route_id") or "manual",
                        entry.get("campaign_id"),
                        message_json,
                        events_json,
                        idem,
                        int(entry.get("attempts", 0)),
                        max(1, int(entry.get("max_attempts", 4))),
                        error,
                        keep_retry,
                        new_seq,
                        now,
                        now,
                        pending["delivery_id"],
                    ),
                )
                await self._dismiss_older_same_key_in_tx(conn, str(pending["delivery_id"]), now)
                return str(pending["delivery_id"]), "pending"

        did = str(entry.get("delivery_id") or uuid4())
        new_seq = await self._next_outbox_seq_in_tx(conn)
        await conn.execute(
            """
            INSERT INTO delivery_outbox (
                delivery_id, route_id, campaign_id, destination_id, message_json, events_json,
                update_key, revision, status, attempts, max_attempts, next_retry_at, last_error,
                lease_owner, lease_generation, lease_until, sending_started_at,
                idempotency_key, claim_version, seq, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, NULL, 0, NULL, NULL, ?, 0, ?, ?, ?)
            """,
            (
                did,
                entry.get("route_id") or "manual",
                entry.get("campaign_id"),
                dest,
                message_json,
                events_json,
                update_key,
                status,
                int(entry.get("attempts", 0)),
                max(1, int(entry.get("max_attempts", 4))),
                next_retry,
                error,
                idem,
                new_seq,
                now,
                now,
            ),
        )
        if update_key:
            await self._dismiss_older_same_key_in_tx(conn, did, now)
        return did, status

    @classmethod
    async def _dismiss_older_same_key_in_tx(
        cls, conn: aiosqlite.Connection, delivery_id: str, now: str
    ) -> int:
        """Dismiss queued rows for the same update key that strictly precede ``delivery_id``."""
        async with conn.execute(
            "SELECT destination_id, update_key, seq FROM delivery_outbox WHERE delivery_id = ?",
            (delivery_id,),
        ) as cur:
            target = await cur.fetchone()
        if target is None or not target["update_key"]:
            return 0
        dest_id = str(target["destination_id"])
        update_key = str(target["update_key"])
        target_seq = int(target["seq"] or 0)
        async with conn.execute(
            """
            SELECT delivery_id, idempotency_key FROM delivery_outbox
            WHERE status IN ('pending', 'dead_letter')
              AND delivery_id != ?
              AND destination_id = ?
              AND update_key = ?
              AND seq < ?
            """,
            (delivery_id, dest_id, update_key, target_seq),
        ) as cur:
            older_rows = await cur.fetchall()
        if not older_rows:
            return 0
        for orow in older_rows:
            if orow["idempotency_key"]:
                await cls._record_idempotency_outcome_in_tx(
                    conn,
                    dest_id,
                    str(orow["idempotency_key"]),
                    str(orow["delivery_id"]),
                    "dismissed",
                    now,
                )
        cur = await conn.execute(
            """
            UPDATE delivery_outbox
            SET status = 'dismissed', next_retry_at = NULL,
                last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                updated_at = ?
            WHERE status IN ('pending', 'dead_letter')
              AND delivery_id != ?
              AND destination_id = ?
              AND update_key = ?
              AND seq < ?
            """,
            (now, delivery_id, dest_id, update_key, target_seq),
        )
        return int(cur.rowcount or 0)

    @staticmethod
    async def _has_newer_update_in_tx(
        conn: aiosqlite.Connection,
        destination_id: str,
        update_key: str,
        seq: int,
        exclude_delivery_id: str,
    ) -> bool:
        """Return True if a strictly newer authoritative update exists for this key."""
        async with conn.execute(
            """
            SELECT 1 FROM delivery_outbox
            WHERE destination_id = ?
              AND update_key = ?
              AND delivery_id != ?
              AND status IN ('pending', 'processing', 'delivered')
              AND seq > ?
            """,
            (destination_id, update_key, exclude_delivery_id, int(seq)),
        ) as cur:
            return (await cur.fetchone()) is not None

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
        """Record an already-failed delivery (attempts=1). ``revision`` is accepted but unused."""
        del revision
        capped_max = max(1, int(max_attempts))
        if status_override == "uncertain":
            status = "uncertain"
        else:
            status = "dead_letter" if capped_max <= 1 or next_retry_at is None else "pending"
        [(did, persisted)] = await self.enqueue_outbound(
            [
                {
                    "route_id": route_id,
                    "destination_id": destination_id,
                    "message": message_dict,
                    "events": events,
                    "error": error,
                    "status": status,
                    "attempts": 1,
                    "max_attempts": capped_max,
                    "next_retry_at": next_retry_at,
                    "update_key": update_key,
                    "delivery_id": delivery_id,
                }
            ]
        )
        return did or "", persisted

    async def enqueue_delivery_retry(self, **kwargs: Any) -> str:
        did, _status = await self.enqueue_delivery_retry_with_status(**kwargs)
        return did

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
        route_id: str | None = None,
        campaign_id: str | None = None,
        destination_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if statuses:
            clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
            params.extend(statuses)
        if route_id is not None:
            clauses.append("route_id = ?")
            params.append(route_id)
        if campaign_id is not None:
            clauses.append("campaign_id = ?")
            params.append(campaign_id)
        if destination_id is not None:
            clauses.append("destination_id = ?")
            params.append(destination_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"""
            SELECT * FROM delivery_outbox
            {where}
            ORDER BY CASE status
                WHEN 'uncertain' THEN 0
                WHEN 'dead_letter' THEN 1
                WHEN 'pending' THEN 2
                WHEN 'processing' THEN 3
                ELSE 4
            END,
            updated_at DESC
            LIMIT ?
        """
        params.append(limit)
        async with conn.execute(query, tuple(params)) as cur:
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
            ORDER BY next_retry_at ASC, created_at ASC
            LIMIT ?
            """,
            (cutoff, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_delivery_safe(r) for r in rows]

    _CLAIMABLE_SQL = """
        status = 'pending' AND next_retry_at IS NOT NULL AND next_retry_at <= ?
        AND NOT (
            update_key IS NOT NULL AND update_key != '' AND EXISTS (
                SELECT 1 FROM delivery_outbox AS busy
                WHERE busy.status = 'processing'
                  AND busy.destination_id = delivery_outbox.destination_id
                  AND busy.update_key = delivery_outbox.update_key
            )
        )
        AND NOT EXISTS (
            SELECT 1 FROM delivery_rate_limits AS limits
            WHERE limits.destination_id = delivery_outbox.destination_id
              AND limits.update_key = delivery_outbox.update_key
              AND limits.until_at > ?
        )
    """

    async def _claim_in_tx(
        self,
        conn: aiosqlite.Connection,
        rows: list[aiosqlite.Row],
        *,
        owner: str,
        lease_until: str,
        now: str,
        from_statuses: tuple[str, ...] = ("pending",),
    ) -> list[dict[str, Any]]:
        claimed: list[dict[str, Any]] = []
        status_sql = ", ".join("?" for _ in from_statuses)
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
                    WHERE delivery_id = ?
                    """,
                    (err, now, did),
                )
                continue
            cur = await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = 'processing', lease_owner = ?,
                    lease_generation = lease_generation + 1, lease_until = ?,
                    sending_started_at = NULL, claim_version = 7, updated_at = ?
                WHERE delivery_id = ? AND status IN ({status_sql})
                """,
                (owner, lease_until, now, did, *from_statuses),
            )
            if (cur.rowcount or 0) == 0:
                continue
            item.update(
                {
                    "previous_status": item["status"],
                    "status": "processing",
                    "lease_owner": owner,
                    "lease_generation": int(item.get("lease_generation") or 0) + 1,
                    "lease_until": lease_until,
                    "claim_version": 7,
                    "updated_at": now,
                }
            )
            claimed.append(item)
        return claimed

    async def claim_due_deliveries(
        self,
        *,
        now_iso: str | None = None,
        limit: int = 20,
        lease_owner: str | None = None,
        lease_seconds: float = 300.0,
        delivery_ids: Collection[str] | None = None,
        first_attempts_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Atomically claim due pending rows (optionally restricted to ``delivery_ids``).

        Rows whose update key already has a row in flight are skipped, so updates for the same
        message are always sent one at a time and in order. Corrupt rows are quarantined.
        """
        now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(UTC)
        cutoff = now_iso or now_dt.isoformat()
        now = _iso_now()
        owner = lease_owner or self.worker_id
        lease_until = (now_dt + timedelta(seconds=max(1.0, float(lease_seconds)))).isoformat()
        params: list[Any] = [cutoff, cutoff]
        extra_filter = ""
        if delivery_ids is not None:
            ids = [str(d) for d in delivery_ids if d]
            if not ids:
                return []
            extra_filter += f" AND delivery_id IN ({', '.join('?' for _ in ids)})"
            params.extend(ids)
        if first_attempts_only:
            extra_filter += " AND attempts = 0"
        params.append(int(limit))
        async with self._transaction() as conn:
            async with conn.execute(
                f"""
                SELECT * FROM delivery_outbox
                WHERE {self._CLAIMABLE_SQL} {extra_filter}
                ORDER BY next_retry_at ASC, seq ASC, created_at ASC
                LIMIT ?
                """,
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return []
            return await self._claim_in_tx(
                conn, list(rows), owner=owner, lease_until=lease_until, now=now
            )

    async def claim_delivery_for_retry(
        self,
        delivery_id: str,
        *,
        lease_owner: str | None = None,
        lease_seconds: float = 300.0,
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Claim one ``pending`` or ``dead_letter`` row for an operator-initiated retry.

        Returns ``(item, previous_status)``; ``(None, None)`` if unknown;
        ``(None, "stale_conflict")`` if concurrency checks no longer match the stored row;
        ``(item, "non_retryable")`` if the row is a diagnostic dead letter;
        ``(item, None)`` if the row is not retryable, superseded, or currently in flight.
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
            item = self._row_to_delivery_safe(row)
            if (
                (expected_seq is not None and int(item.get("seq") or 0) != int(expected_seq))
                or (
                    expected_status is not None
                    and str(item.get("status") or "") != str(expected_status)
                )
                or (
                    expected_lease_generation is not None
                    and int(item.get("lease_generation") or 0) != int(expected_lease_generation)
                )
            ):
                return None, "stale_conflict"
            if item["status"] not in ("pending", "dead_letter"):
                return item, None
            if is_non_retryable_delivery(item):
                return item, "non_retryable"
            if item.get("update_key"):
                if await self._has_newer_update_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["update_key"]),
                    int(item.get("seq") or 0),
                    delivery_id,
                ):
                    await conn.execute(
                        """
                        UPDATE delivery_outbox
                        SET status = 'dismissed', next_retry_at = NULL,
                            last_error = (
                                COALESCE(last_error, '') || ' [superseded by newer update]'
                            ),
                            updated_at = ?
                        WHERE delivery_id = ? AND status IN ('pending', 'dead_letter')
                        """,
                        (now, delivery_id),
                    )
                    if item.get("idempotency_key"):
                        await self._record_idempotency_outcome_in_tx(
                            conn,
                            str(item["destination_id"]),
                            str(item["idempotency_key"]),
                            delivery_id,
                            "dismissed",
                            now,
                        )
                    refreshed = await self._fetch_item_in_tx(conn, delivery_id)
                    return refreshed, None
                if await self._rate_limit_in_tx(
                    conn, item["destination_id"], item["update_key"], now
                ):
                    return item, None
                async with conn.execute(
                    """
                    SELECT 1 FROM delivery_outbox
                    WHERE status = 'processing' AND destination_id = ? AND update_key = ?
                    """,
                    (item["destination_id"], item["update_key"]),
                ) as cur:
                    if await cur.fetchone() is not None:
                        return item, None
            claimed = await self._claim_in_tx(
                conn,
                [row],
                owner=owner,
                lease_until=lease_until,
                now=now,
                from_statuses=("pending", "dead_letter"),
            )
            if not claimed:
                refreshed = await self._fetch_item_in_tx(conn, delivery_id)
                return refreshed, None
            return claimed[0], str(claimed[0]["previous_status"])

    async def _fetch_item_in_tx(
        self, conn: aiosqlite.Connection, delivery_id: str
    ) -> dict[str, Any] | None:
        async with conn.execute(
            "SELECT * FROM delivery_outbox WHERE delivery_id = ?", (delivery_id,)
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_delivery_safe(row) if row is not None else None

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

    @staticmethod
    def _fence(
        where: str,
        params: list[Any],
        lease_owner: str | None,
        lease_generation: int | None,
    ) -> str:
        if lease_generation is not None:
            where += " AND lease_generation = ?"
            params.append(int(lease_generation))
        if lease_owner is not None:
            where += " AND lease_owner = ?"
            params.append(lease_owner)
        return where

    async def mark_delivery_delivered(
        self,
        delivery_id: str,
        *,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        now = _iso_now()
        params: list[Any] = [now, delivery_id]
        where = self._fence(
            "WHERE delivery_id = ? AND status = 'processing'", params, lease_owner, lease_generation
        )
        async with self._transaction() as conn:
            item = await self._fetch_item_in_tx(conn, delivery_id)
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
            if (cur.rowcount or 0) == 0:
                return False
            if item and item.get("idempotency_key"):
                await self._record_idempotency_outcome_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["idempotency_key"]),
                    delivery_id,
                    "delivered",
                    now,
                )
            await self._dismiss_older_same_key_in_tx(conn, delivery_id, now)
            return True

    async def mark_delivery_retry_failed(
        self,
        delivery_id: str,
        *,
        error: str,
        attempts: int,
        next_retry_at: str | None,
        dead_letter: bool,
        rate_limit_until: str | None = None,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
        return_status: bool = False,
    ) -> bool | str:
        """Return a claimed row to ``pending`` (or ``dead_letter``).

        If a newer authoritative update for the same key exists, this older row is dismissed
        instead, while any learned retry/rate-limit deadline is transferred to the newer pending
        row. With return_status, a successful transition returns its actual status.
        A lost lease always returns False.
        """
        now = _iso_now()
        async with self._transaction() as conn:
            item = await self._fetch_item_in_tx(conn, delivery_id)
            superseded = False
            if item is not None and item.get("update_key"):
                superseded = await self._has_newer_update_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["update_key"]),
                    int(item.get("seq") or 0),
                    delivery_id,
                )
            if superseded:
                status, retry_ts = "dismissed", None
                error = f"{error} [superseded by newer update]"
            else:
                status = "dead_letter" if dead_letter else "pending"
                retry_ts = None if dead_letter else next_retry_at
            params: list[Any] = [status, int(attempts), retry_ts, error, now, delivery_id]
            where = self._fence(
                "WHERE delivery_id = ? AND status = 'processing'",
                params,
                lease_owner,
                lease_generation,
            )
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
            if (cur.rowcount or 0) == 0:
                return False
            if superseded and item is not None and item.get("idempotency_key"):
                await self._record_idempotency_outcome_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["idempotency_key"]),
                    delivery_id,
                    "dismissed",
                    now,
                )
            if rate_limit_until and item and item.get("update_key"):
                # Persist only after the ownership fence succeeds. The successor may
                # arrive either before or after this transaction, including after restart.
                await conn.execute(
                    """
                    INSERT INTO delivery_rate_limits (destination_id, update_key, until_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(destination_id, update_key) DO UPDATE SET
                        until_at = MAX(delivery_rate_limits.until_at, excluded.until_at)
                    """,
                    (item["destination_id"], item["update_key"], rate_limit_until),
                )
            # Transfer any learned retry/rate-limit deadline to a newer pending update for the
            # same key so dismissing this older attempt never drops an active Retry-After window.
            transfer_ts = _max_iso_ts(next_retry_at if superseded else None, rate_limit_until)
            if transfer_ts and item is not None and item.get("update_key"):
                async with conn.execute(
                    """
                    SELECT delivery_id, next_retry_at FROM delivery_outbox
                    WHERE destination_id = ? AND update_key = ?
                      AND status = 'pending' AND seq > ?
                    """,
                    (
                        str(item["destination_id"]),
                        str(item["update_key"]),
                        int(item.get("seq") or 0),
                    ),
                ) as pcur:
                    for prow in await pcur.fetchall():
                        merged = _max_iso_ts(prow["next_retry_at"], transfer_ts)
                        if merged != prow["next_retry_at"]:
                            await conn.execute(
                                """
                                UPDATE delivery_outbox
                                SET next_retry_at = ?, updated_at = ?
                                WHERE delivery_id = ?
                                """,
                                (merged, now, prow["delivery_id"]),
                            )
            return status if return_status else True

    async def mark_delivery_uncertain(
        self,
        delivery_id: str,
        *,
        error: str,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        """Record an in-flight delivery whose external outcome is unknown (operator decides)."""
        now = _iso_now()
        params: list[Any] = [error, now, delivery_id]
        where = self._fence(
            "WHERE delivery_id = ? AND status = 'processing'", params, lease_owner, lease_generation
        )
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
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> bool:
        """Dismiss a queued/dead-letter/uncertain delivery.

        In-flight ``processing`` rows are NEVER dismissed so active sender ownership and
        per-update-key serialization can never be bypassed.
        """
        now = _iso_now()
        params: list[Any] = [reason, now, delivery_id]
        clause = "WHERE delivery_id = ? AND status IN ('pending', 'dead_letter', 'uncertain')"
        if expected_seq is not None:
            clause += " AND seq = ?"
            params.append(int(expected_seq))
        if expected_status is not None:
            clause += " AND status = ?"
            params.append(str(expected_status))
        if expected_lease_generation is not None:
            clause += " AND lease_generation = ?"
            params.append(int(expected_lease_generation))
        where = self._fence(
            clause,
            params,
            lease_owner,
            lease_generation,
        )
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = 'dismissed', next_retry_at = NULL,
                    last_error = COALESCE(?, last_error),
                    lease_owner = NULL, lease_until = NULL, updated_at = ?
                {where}
                """,
                tuple(params),
            )
            if (cur.rowcount or 0) == 0:
                return False
            async with conn.execute(
                "SELECT destination_id, idempotency_key FROM delivery_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ) as lookup:
                item = await lookup.fetchone()
            if item and item["idempotency_key"]:
                await self._record_idempotency_outcome_in_tx(
                    conn,
                    item["destination_id"],
                    item["idempotency_key"],
                    delivery_id,
                    "dismissed",
                    now,
                )
            return True

    async def reconcile_uncertain_delivery(
        self,
        delivery_id: str,
        action: str,
        *,
        external_message_id: str | None = None,
    ) -> str | None:
        """Operator resolution of an ``uncertain`` row after verifying the destination.

        ``resend`` re-queues it for immediate delivery (or dismisses it if a strictly newer
        pending, processing, or delivered update for the same key already exists);
        ``mark_delivered`` records it as delivered and, when a verified ``external_message_id``
        is supplied for an updateable delivery, binds ``posted_messages`` in the same transaction
        unless a newer delivered row already exists for that key.
        Returns the new status, or ``None`` if the row is not ``uncertain``.
        """
        if action not in ("resend", "mark_delivered"):
            raise ValueError("action must be 'resend' or 'mark_delivered'")
        clean_ext_id = validate_external_message_id(external_message_id)
        if clean_ext_id and action != "mark_delivered":
            raise ValueError("external_message_id is only valid when action is 'mark_delivered'")
        now = _iso_now()
        async with self._transaction() as conn:
            item = await self._fetch_item_in_tx(conn, delivery_id)
            if item is None or item["status"] != "uncertain":
                return None
            note: str | None = None
            if action == "mark_delivered":
                new_status = "delivered"
                retry_ts = None
            else:
                new_status, retry_ts = "pending", now
                if item.get("update_key") and await self._has_newer_update_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["update_key"]),
                    int(item.get("seq") or 0),
                    delivery_id,
                ):
                    new_status, retry_ts = "dismissed", None
                    note = " [superseded by newer update]"
            await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = ?, next_retry_at = ?, sending_started_at = NULL,
                    last_error = CASE WHEN ? IS NULL THEN last_error
                                      ELSE COALESCE(last_error, '') || ? END,
                    lease_owner = NULL, lease_until = NULL, updated_at = ?
                WHERE delivery_id = ? AND status = 'uncertain'
                """,
                (new_status, retry_ts, note, note, now, delivery_id),
            )
            if new_status == "delivered":
                if clean_ext_id and item.get("update_key"):
                    dest_id = str(item["destination_id"])
                    update_key = str(item["update_key"])
                    async with conn.execute(
                        """
                        SELECT 1 FROM delivery_outbox
                        WHERE destination_id = ?
                          AND update_key = ?
                          AND delivery_id != ?
                          AND status = 'delivered'
                          AND seq > ?
                        """,
                        (dest_id, update_key, delivery_id, int(item.get("seq") or 0)),
                    ) as cur:
                        has_newer_delivered = (await cur.fetchone()) is not None
                    if not has_newer_delivered:
                        await conn.execute(
                            """
                            INSERT INTO posted_messages
                                (destination_id, update_key, external_message_id, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(destination_id, update_key) DO UPDATE SET
                                external_message_id = excluded.external_message_id,
                                updated_at = excluded.updated_at
                            """,
                            (dest_id, update_key, clean_ext_id, now),
                        )
                if item.get("idempotency_key"):
                    await self._record_idempotency_outcome_in_tx(
                        conn,
                        str(item["destination_id"]),
                        str(item["idempotency_key"]),
                        delivery_id,
                        "delivered",
                        now,
                    )
                await self._dismiss_older_same_key_in_tx(conn, delivery_id, now)
            elif new_status == "dismissed" and item.get("idempotency_key"):
                await self._record_idempotency_outcome_in_tx(
                    conn,
                    str(item["destination_id"]),
                    str(item["idempotency_key"]),
                    delivery_id,
                    "dismissed",
                    now,
                )
            return new_status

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
        """Recover rows stranded in ``processing`` past their lease without blind resends.

        * Rows in ``active_delivery_ids`` (executing in this process) are never touched.
        * A key recorded as accepted by a pre-Wave-7 build reconciles to ``delivered``.
        * A row claimed by this version that never reached the sink returns to ``pending``.
        * Otherwise the external outcome is unknown: an **edit** of an existing message is
          safe to repeat and returns to ``pending``; a **create** becomes ``uncertain``.
          Rows claimed by older versions (no send marker) are treated as unknown.
        * A row that would return to ``pending`` while a newer update for the same key is
          queued is dismissed instead.
        """
        now_dt = datetime.fromisoformat(now_iso) if now_iso else datetime.now(UTC)
        now = now_dt.isoformat()
        cutoff = (now_dt - timedelta(seconds=max(1.0, float(stale_after_seconds)))).isoformat()
        active_ids = [str(did) for did in (active_delivery_ids or ()) if did]
        exclusion = ""
        select_params: list[Any] = [now, cutoff]
        if active_ids:
            exclusion = f" AND delivery_id NOT IN ({', '.join('?' for _ in active_ids)})"
            select_params.extend(active_ids)

        async with self._transaction() as conn:
            async with conn.execute(
                f"""
                SELECT * FROM delivery_outbox
                WHERE status = 'processing'
                  AND ((lease_until IS NOT NULL AND lease_until <= ?) OR updated_at <= ?)
                  {exclusion}
                """,
                tuple(select_params),
            ) as cur:
                stale_rows = await cur.fetchall()

            transitioned = 0
            for srow in stale_rows:
                item = self._row_to_delivery_safe(srow)
                did = str(item["delivery_id"])
                dest_id = str(item["destination_id"])
                msg = item["message"]
                update_key = item.get("update_key")

                legacy_keys = [f"outbox:{did}"]
                if isinstance(msg, dict) and msg.get("idempotency_key"):
                    legacy_keys.insert(0, str(msg["idempotency_key"]))
                legacy_accepted = False
                for key in legacy_keys:
                    if await self._legacy_key_accepted_in_tx(conn, dest_id, key):
                        legacy_accepted = True
                        break

                is_edit = False
                if (
                    update_key
                    and isinstance(msg, dict)
                    and msg.get("post_mode") == "update_or_create"
                ):
                    async with conn.execute(
                        """
                        SELECT 1 FROM posted_messages
                        WHERE destination_id = ? AND update_key = ?
                        """,
                        (dest_id, update_key),
                    ) as pcur:
                        is_edit = await pcur.fetchone() is not None
                never_sent = (
                    item.get("sending_started_at") is None
                    and int(item.get("claim_version") or 0) >= 7
                )

                if legacy_accepted:
                    new_status, note = "delivered", None
                elif await self._legacy_revision_superseded(conn, srow):
                    new_status = "dismissed"
                    note = " [superseded by previously accepted revision]"
                elif never_sent or is_edit:
                    new_status, note = "pending", None
                    if update_key and await self._has_newer_update_in_tx(
                        conn, dest_id, str(update_key), int(item.get("seq") or 0), did
                    ):
                        new_status = "dismissed"
                        note = " [superseded by newer update]"
                else:
                    new_status = "uncertain"
                    note = " [lease expired; external outcome unknown - verify before resending]"

                cur = await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = ?,
                        next_retry_at = CASE WHEN ? = 'pending' THEN ? ELSE NULL END,
                        last_error = CASE WHEN ? IS NULL THEN last_error
                                          ELSE COALESCE(last_error, '') || ? END,
                        lease_owner = NULL,
                        lease_generation = lease_generation + 1,
                        lease_until = NULL,
                        sending_started_at = NULL,
                        updated_at = ?
                    WHERE delivery_id = ? AND status = 'processing'
                    """,
                    (new_status, new_status, now, note, note, now, did),
                )
                if (cur.rowcount or 0) > 0:
                    if new_status == "delivered" and item.get("idempotency_key"):
                        await self._record_idempotency_outcome_in_tx(
                            conn, dest_id, str(item["idempotency_key"]), did, "delivered", now
                        )
                    elif new_status == "dismissed" and item.get("idempotency_key"):
                        await self._record_idempotency_outcome_in_tx(
                            conn, dest_id, str(item["idempotency_key"]), did, "dismissed", now
                        )
                    transitioned += int(cur.rowcount or 0)
            return transitioned

    _PROTECT_SUPERSEDING_DELIVERED_SQL = """
        NOT (
            status = 'delivered'
            AND update_key IS NOT NULL AND update_key != ''
            AND EXISTS (
                SELECT 1 FROM delivery_outbox AS older
                WHERE older.destination_id = delivery_outbox.destination_id
                  AND older.update_key = delivery_outbox.update_key
                  AND older.status IN ('pending', 'dead_letter', 'processing', 'uncertain')
                  AND older.seq < delivery_outbox.seq
            )
            AND NOT EXISTS (
                SELECT 1 FROM delivery_outbox AS newer
                WHERE newer.destination_id = delivery_outbox.destination_id
                  AND newer.update_key = delivery_outbox.update_key
                  AND newer.status = 'delivered'
                  AND (
                      newer.seq > delivery_outbox.seq
                      OR (
                          newer.seq = delivery_outbox.seq
                          AND newer.delivery_id > delivery_outbox.delivery_id
                      )
                  )
            )
        )
    """

    async def purge_finished_deliveries(self, keep_recent: int = 100) -> int:
        async with self._transaction() as conn:
            cur = await conn.execute(
                f"""
                DELETE FROM delivery_outbox
                WHERE status IN ('delivered', 'dismissed')
                  AND {self._PROTECT_SUPERSEDING_DELIVERED_SQL}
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
            await conn.execute("DELETE FROM delivery_rate_limits WHERE until_at <= ?", (now,))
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
            await conn.execute(
                "DELETE FROM accepted_idempotency_keys WHERE accepted_at <= ?",
                (seen_cutoff,),
            )
            cur_outbox = await conn.execute(
                f"""
                DELETE FROM delivery_outbox
                WHERE status IN ('delivered', 'dismissed')
                  AND {self._PROTECT_SUPERSEDING_DELIVERED_SQL}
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
