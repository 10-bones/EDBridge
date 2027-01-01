"""Users, sessions, memberships, entity states, and trust store mixin for StateStore."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4


class AuthStateMixin:
    """RBAC users/sessions, entity state snapshots, security keys, and plugin trust store."""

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
        now = self._now()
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

    async def get_user_by_username_ci(self, username: str) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1",
            (username,),
        ) as cur:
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
                    self._now(),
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
        now = self._now()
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
                    self._now(),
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
                (key_name, new_value, self._now()),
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
                (key_id, publisher, public_key_pem, self._now()),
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

