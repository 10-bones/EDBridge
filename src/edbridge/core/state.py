"""Async SQLite persistence store (checkpoints, buffers, messages, history)."""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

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
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 1,
    max_attempts INTEGER NOT NULL DEFAULT 4,
    next_retry_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_delivery_outbox_due
    ON delivery_outbox(status, next_retry_at);
"""


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    """Lightweight SQLite persistence backed by aiosqlite in WAL mode."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(_SCHEMA)
        # Safe additive migration for existing SQLite databases
        async with self._conn.execute("PRAGMA table_info(run_history)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "triggered_by" not in cols:
            await self._conn.execute("ALTER TABLE run_history ADD COLUMN triggered_by TEXT")

        async with self._conn.execute("PRAGMA table_info(delivery_outbox)") as cur:
            outbox_cols = {row["name"] for row in await cur.fetchall()}
        if "events_json" not in outbox_cols:
            await self._conn.execute("ALTER TABLE delivery_outbox ADD COLUMN events_json TEXT")
        if "update_key" not in outbox_cols:
            await self._conn.execute("ALTER TABLE delivery_outbox ADD COLUMN update_key TEXT")
        # Recover any deliveries interrupted mid-flight by an abrupt process crash
        await self._conn.execute(
            "UPDATE delivery_outbox SET status = 'pending', updated_at = ? "
            "WHERE status = 'processing'",
            (_iso_now(),),
        )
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
        async with self._write_lock:
            async with conn.execute(
                "INSERT INTO event_buffer (route_id, event_json, created_at) VALUES (?, ?, ?)",
                (route_id, event_json, _iso_now()),
            ) as cur:
                rowid = int(cur.lastrowid or 0)
            await conn.commit()
            return rowid

    async def drain_buffered_events(self, route_id: str) -> list[str]:
        conn = self._require_conn()
        async with self._write_lock:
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
        triggered_by: str | None = None,
        created_at: str | None = None,
    ) -> None:
        conn = self._require_conn()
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
        await conn.commit()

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
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR IGNORE INTO seen_events (owner_id, event_id, seen_at)
            VALUES (?, ?, ?)
            """,
            (owner_id, event_id, _iso_now()),
        )
        await conn.commit()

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
        conn = self._require_conn()
        uid = str(uuid4())
        now = _iso_now()
        await conn.execute(
            """
            INSERT INTO users
                (user_id, username, password_hash, role, cmdr_name, target_id, disabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (uid, username, password_hash, role, cmdr_name, target_id, now),
        )
        await conn.commit()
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
        conn = self._require_conn()
        cur = await conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        await conn.commit()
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
        conn = self._require_conn()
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
        cur = await conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE user_id = ?", params)
        await conn.commit()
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
        conn = self._require_conn()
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
                json.dumps(sorted(set(allowed_targets))) if allowed_targets is not None else None,
                (
                    json.dumps(sorted(set(allowed_destinations)))
                    if allowed_destinations is not None
                    else None
                ),
                _iso_now(),
            ),
        )
        await conn.commit()

    async def delete_campaign_membership(self, user_id: str, campaign_id: str) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "DELETE FROM campaign_memberships WHERE user_id = ? AND campaign_id = ?",
            (user_id, campaign_id),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def create_session(self, token_hash: str, user_id: str, ttl_seconds: int) -> None:
        conn = self._require_conn()
        now = datetime.now(UTC)
        exp = now + timedelta(seconds=ttl_seconds)
        await conn.execute(
            (
                "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)"
            ),
            (token_hash, user_id, exp.isoformat(), now.isoformat()),
        )
        await conn.commit()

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
        conn = self._require_conn()
        await conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        await conn.commit()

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
        conn = self._require_conn()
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
        await conn.commit()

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
        conn = self._require_conn()
        async with self._write_lock:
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
            await conn.commit()
            async with conn.execute(
                "SELECT key_value FROM security_keys WHERE key_name = ?",
                (key_name,),
            ) as cur:
                row = await cur.fetchone()
            return str(row["key_value"]) if row is not None else new_value

    async def save_trusted_plugin(self, record: dict[str, Any]) -> None:
        """Persist a signed plugin trust record."""
        conn = self._require_conn()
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
        await conn.commit()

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
        conn = self._require_conn()
        cur = await conn.execute(
            "DELETE FROM trusted_plugins WHERE plugin_id = ?",
            (plugin_id,),
        )
        await conn.commit()
        return cur.rowcount > 0

    # --- Trusted Ed25519 publisher public keys ---

    async def save_trusted_publisher(
        self, *, key_id: str, publisher: str, public_key_pem: str
    ) -> None:
        conn = self._require_conn()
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
        await conn.commit()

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
        conn = self._require_conn()
        async with self._write_lock:
            cur = await conn.execute(
                "DELETE FROM trusted_publishers WHERE key_id = ?",
                (key_id,),
            )
            await conn.commit()
            return cur.rowcount > 0

    # --- Delivery retry & dead-letter outbox ---

    @staticmethod
    def _row_to_delivery(row: aiosqlite.Row) -> dict[str, Any]:
        keys = set(row.keys())
        raw_events = row["events_json"] if "events_json" in keys else None
        update_key = row["update_key"] if "update_key" in keys else None
        return {
            "delivery_id": row["delivery_id"],
            "route_id": row["route_id"],
            "destination_id": row["destination_id"],
            "message": json.loads(row["message_json"]),
            "events": json.loads(raw_events) if raw_events else [],
            "update_key": update_key,
            "status": row["status"],
            "attempts": int(row["attempts"]),
            "max_attempts": int(row["max_attempts"]),
            "next_retry_at": row["next_retry_at"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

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
    ) -> str:
        conn = self._require_conn()
        did = delivery_id or str(uuid4())
        now = _iso_now()
        capped_max = max(1, int(max_attempts))
        status = "dead_letter" if capped_max <= 1 or next_retry_at is None else "pending"
        retry_ts = None if status == "dead_letter" else next_retry_at
        events_json = json.dumps(events, default=str) if events else None
        async with self._write_lock:
            if update_key:
                await conn.execute(
                    """
                    UPDATE delivery_outbox
                    SET status = 'dismissed', next_retry_at = NULL,
                        last_error = COALESCE(last_error, '') || ' [superseded by newer update]',
                        updated_at = ?
                    WHERE destination_id = ? AND update_key = ? AND status = 'pending'
                    """,
                    (now, destination_id, update_key),
                )
            await conn.execute(
                """
                INSERT INTO delivery_outbox (
                    delivery_id, route_id, destination_id, message_json, events_json, update_key,
                    status, attempts, max_attempts, next_retry_at, last_error,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    route_id,
                    destination_id,
                    json.dumps(message_dict, default=str),
                    events_json,
                    update_key,
                    status,
                    1,
                    capped_max,
                    retry_ts,
                    error,
                    now,
                    now,
                ),
            )
            await conn.commit()
        return did

    async def supersede_pending_update_key(self, destination_id: str, update_key: str) -> int:
        """Dismiss stale queued update_or_create retries once a newer update succeeds."""
        conn = self._require_conn()
        now = _iso_now()
        async with self._write_lock:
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
            await conn.commit()
            return cur.rowcount

    async def get_delivery_outbox_item(self, delivery_id: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM delivery_outbox WHERE delivery_id = ?",
            (delivery_id,),
        ) as cur:
            row = await cur.fetchone()
        return self._row_to_delivery(row) if row is not None else None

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
                ORDER BY CASE status WHEN 'dead_letter' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         updated_at DESC
                LIMIT ?
            """
            params: tuple[Any, ...] = (*statuses, limit)
        else:
            query = """
                SELECT * FROM delivery_outbox
                ORDER BY CASE status WHEN 'dead_letter' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         updated_at DESC
                LIMIT ?
            """
            params = (limit,)
        async with conn.execute(query, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_delivery(r) for r in rows]

    async def fetch_due_deliveries(
        self, *, now_iso: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        cutoff = now_iso or _iso_now()
        async with conn.execute(
            """
            SELECT * FROM delivery_outbox
            WHERE status = 'pending' AND next_retry_at IS NOT NULL AND next_retry_at <= ?
            ORDER BY next_retry_at ASC
            LIMIT ?
            """,
            (cutoff, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_delivery(r) for r in rows]

    async def claim_due_deliveries(
        self, *, now_iso: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Atomically claim due pending deliveries by transitioning them to 'processing'."""
        conn = self._require_conn()
        cutoff = now_iso or _iso_now()
        now = _iso_now()
        async with self._write_lock:
            async with conn.execute(
                """
                SELECT * FROM delivery_outbox
                WHERE status = 'pending' AND next_retry_at IS NOT NULL AND next_retry_at <= ?
                ORDER BY next_retry_at ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return []
            ids = [str(r["delivery_id"]) for r in rows]
            placeholders = ", ".join("?" for _ in ids)
            await conn.execute(
                f"""
                UPDATE delivery_outbox
                SET status = 'processing', updated_at = ?
                WHERE delivery_id IN ({placeholders}) AND status = 'pending'
                """,
                (now, *ids),
            )
            await conn.commit()
            return [self._row_to_delivery(r) for r in rows]

    async def claim_delivery_for_retry(
        self, delivery_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Atomically claim one pending or dead-letter delivery for manual retry.

        Returns ``(item, previous_status)``. If the item does not exist returns ``(None, None)``.
        If already delivered, dismissed, or currently processing returns ``(item, None)``.
        """
        conn = self._require_conn()
        now = _iso_now()
        async with self._write_lock:
            async with conn.execute(
                "SELECT * FROM delivery_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None, None
            item = self._row_to_delivery(row)
            prev_status = str(item["status"])
            if prev_status not in ("pending", "dead_letter"):
                return item, None
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = 'processing', updated_at = ?
                WHERE delivery_id = ? AND status = ?
                """,
                (now, delivery_id, prev_status),
            )
            await conn.commit()
            if (cur.rowcount or 0) == 0:
                return item, None
            return item, prev_status

    async def mark_delivery_delivered(self, delivery_id: str) -> bool:
        conn = self._require_conn()
        now = _iso_now()
        async with self._write_lock:
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = 'delivered', next_retry_at = NULL, last_error = NULL, updated_at = ?
                WHERE delivery_id = ? AND status = 'processing'
                """,
                (now, delivery_id),
            )
            await conn.commit()
            return (cur.rowcount or 0) > 0

    async def mark_delivery_retry_failed(
        self,
        delivery_id: str,
        *,
        error: str,
        attempts: int,
        next_retry_at: str | None,
        dead_letter: bool,
    ) -> bool:
        conn = self._require_conn()
        now = _iso_now()
        status = "dead_letter" if dead_letter else "pending"
        retry_ts = None if dead_letter else next_retry_at
        async with self._write_lock:
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = ?, attempts = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                WHERE delivery_id = ? AND status = 'processing'
                """,
                (status, int(attempts), retry_ts, error, now, delivery_id),
            )
            await conn.commit()
            return (cur.rowcount or 0) > 0

    async def dismiss_delivery(self, delivery_id: str) -> bool:
        conn = self._require_conn()
        now = _iso_now()
        async with self._write_lock:
            cur = await conn.execute(
                """
                UPDATE delivery_outbox
                SET status = 'dismissed', next_retry_at = NULL, updated_at = ?
                WHERE delivery_id = ? AND status IN ('pending', 'dead_letter', 'processing')
                """,
                (now, delivery_id),
            )
            await conn.commit()
            return (cur.rowcount or 0) > 0

    async def count_delivery_outbox(self) -> dict[str, int]:
        conn = self._require_conn()
        counts = {"pending": 0, "dead_letter": 0}
        async with conn.execute(
            """
            SELECT status, COUNT(*) AS cnt FROM delivery_outbox
            WHERE status IN ('pending', 'dead_letter')
            GROUP BY status
            """
        ) as cur:
            for row in await cur.fetchall():
                counts[str(row["status"])] = int(row["cnt"])
        return counts

    async def purge_finished_deliveries(self, keep_recent: int = 100) -> int:
        conn = self._require_conn()
        async with self._write_lock:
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
            await conn.commit()
            return cur.rowcount
