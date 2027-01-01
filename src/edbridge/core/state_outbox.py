"""Delivery outbox persistence mixin and helpers for StateStore."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import aiosqlite

logger = logging.getLogger("edbridge.core.state")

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


_EXTERNAL_MESSAGE_ID_RE = re.compile(
    r"^(?:\$[A-Za-z0-9][A-Za-z0-9._:-]{0,126}|[A-Za-z0-9._:-]{1,128})\Z"
)


def validate_external_message_id(raw: Any) -> str | None:
    """Normalize and validate an optional single-segment external message ID."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("external_message_id must be a string")
    clean = raw.strip()
    if not clean:
        return None
    if (
        clean in (".", "..")
        or clean.lstrip("$") in (".", "..")
        or not _EXTERNAL_MESSAGE_ID_RE.match(clean)
    ):
        raise ValueError(
            "external_message_id must be 1-128 characters using an optional leading '$' "
            "and only letters, digits, '.', '_', ':', or '-' (and must not be '.' or '..')"
        )
    return clean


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


class OutboxStateMixin:
    """Durable delivery outbox, lease fencing, reconciliation, and retention methods."""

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
        item = OutboxStateMixin._row_meta(row)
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
        now = self._now()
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
            encoded_events_cache: dict[int, tuple[Any, str]] = {}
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
        encoded_events_cache: dict[int, tuple[Any, str]] | None = None,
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
            cached = (
                encoded_events_cache.get(cache_key)
                if encoded_events_cache is not None
                else None
            )
            if cached is not None and cached[0] is events:
                events_json: str | None = cached[1]
            else:
                events_json = json.dumps(events, default=str)
                if encoded_events_cache is not None:
                    encoded_events_cache[cache_key] = (events, events_json)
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

    async def list_delivery_outbox_filtered(
        self,
        *,
        predicate: Callable[[dict[str, Any]], bool],
        statuses: list[str] | None = None,
        route_id: str | None = None,
        campaign_id: str | None = None,
        destination_id: str | None = None,
        limit: int = 50,
        page_size: int = 250,
    ) -> list[dict[str, Any]]:
        """Stream delivery outbox rows in priority order until *limit* rows match *predicate*."""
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
        """
        matched: list[dict[str, Any]] = []
        batch = max(1, int(page_size))
        cap = max(1, int(limit))
        async with conn.execute(query, tuple(params)) as cur:
            while len(matched) < cap:
                rows = await cur.fetchmany(batch)
                if not rows:
                    break
                for row in rows:
                    item = self._row_to_delivery_safe(row)
                    if predicate(item):
                        matched.append(item)
                        if len(matched) >= cap:
                            break
        return matched

    async def count_delivery_outbox_filtered(
        self,
        *,
        predicate: Callable[[dict[str, Any]], bool],
        page_size: int = 250,
    ) -> dict[str, int]:
        """Count authorized ``pending``, ``dead_letter``, and ``uncertain`` rows."""
        conn = self._require_conn()
        counts = {"pending": 0, "dead_letter": 0, "uncertain": 0}
        batch = max(1, int(page_size))
        async with conn.execute(
            """
            SELECT * FROM delivery_outbox
            WHERE status IN ('pending', 'dead_letter', 'uncertain')
            """
        ) as cur:
            while True:
                rows = await cur.fetchmany(batch)
                if not rows:
                    break
                for row in rows:
                    item = self._row_to_delivery_safe(row)
                    st = str(item.get("status") or "")
                    if st in counts and predicate(item):
                        counts[st] += 1
        return counts

    async def fetch_due_deliveries(
        self, *, now_iso: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        cutoff = now_iso or self._now()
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
        now = self._now()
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
        now = self._now()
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
        now = self._now()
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
        now = self._now()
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
        now = self._now()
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
        now = self._now()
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
        now = self._now()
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
