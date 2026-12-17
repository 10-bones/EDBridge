"""Async SQLite persistence store (checkpoints, buffers, messages, history)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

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
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_history_created ON run_history (created_at DESC);

CREATE TABLE IF NOT EXISTS seen_events (
    owner_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, event_id)
);
"""


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    """Lightweight SQLite persistence backed by aiosqlite in WAL mode."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("StateStore is not initialized. Call initialize() first.")
        return self._conn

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
        conn = self._require_conn()
        payload = json.dumps(value, default=str)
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
        await conn.commit()

    async def delete_state(self, owner_id: str, key: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            "DELETE FROM plugin_state WHERE owner_id = ? AND key = ?",
            (owner_id, key),
        )
        await conn.commit()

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
        conn = self._require_conn()
        cur = await conn.execute(
            "INSERT INTO event_buffer (route_id, event_json, created_at) VALUES (?, ?, ?)",
            (route_id, event_json, _iso_now()),
        )
        await conn.commit()
        return int(cur.lastrowid or 0)

    async def drain_buffered_events(self, route_id: str) -> list[str]:
        conn = self._require_conn()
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
        await conn.commit()
        return [row["event_json"] for row in rows]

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
        conn = self._require_conn()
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
        await conn.commit()

    async def delete_posted_message(self, destination_id: str, update_key: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            "DELETE FROM posted_messages WHERE destination_id = ? AND update_key = ?",
            (destination_id, update_key),
        )
        await conn.commit()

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
        created_at: str | None = None,
    ) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR REPLACE INTO run_history
                (run_id, route_id, trigger_mode, status, events_in, messages_out,
                 duration_ms, error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                created_at or _iso_now(),
            ),
        )
        await conn.commit()

    async def get_run_history(
        self, limit: int = 50, route_id: str | None = None
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        if route_id is not None:
            query = (
                "SELECT * FROM run_history WHERE route_id = ? "
                "ORDER BY created_at DESC LIMIT ?"
            )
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
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR IGNORE INTO seen_events (owner_id, event_id, seen_at)
            VALUES (?, ?, ?)
            """,
            (owner_id, event_id, _iso_now()),
        )
        await conn.commit()
