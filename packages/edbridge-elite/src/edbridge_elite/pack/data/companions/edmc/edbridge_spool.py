"""Durable sqlite3 FIFO spool for the EDMC companion plugin.

Uses only Python stdlib modules explicitly bundled by EDMC (sqlite3, json,
hashlib, threading, time). Compatible with Python 3.9+.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from typing import Any


def make_event_id(fid: str, entry: dict[str, Any]) -> str:
    """Return a stable SHA-256 event_id so replays deduplicate in ED-Bridge."""
    canonical = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{fid}|{canonical}".encode()).hexdigest()


class EventSpool:
    """Thread-safe SQLite-backed FIFO queue for unsent EDMC events."""

    def __init__(self, db_path: str, max_items: int = 10_000) -> None:
        self._db_path = db_path
        self._max_items = max_items
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spool (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def enqueue(self, item: dict[str, Any]) -> None:
        raw = json.dumps(item, separators=(",", ":"), default=str)
        with self._lock:
            self._conn.execute(
                "INSERT INTO spool (payload_json, created_at) VALUES (?, ?)",
                (raw, time.time()),
            )
            # Trim oldest rows if spool exceeds cap
            cur = self._conn.execute("SELECT COUNT(*) FROM spool")
            total = int(cur.fetchone()[0])
            if total > self._max_items:
                excess = total - self._max_items
                self._conn.execute(
                    "DELETE FROM spool WHERE id IN (SELECT id FROM spool ORDER BY id ASC LIMIT ?)",
                    (excess,),
                )
            self._conn.commit()

    def peek(self, limit: int = 25) -> list[tuple[int, dict[str, Any]]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, payload_json FROM spool ORDER BY id ASC LIMIT ?",
                (limit,),
            )
            rows = cur.fetchall()
        result: list[tuple[int, dict[str, Any]]] = []
        for row_id, raw in rows:
            try:
                result.append((int(row_id), json.loads(raw)))
            except Exception:
                # Corrupt row will be discarded on next delete
                result.append((int(row_id), {}))
        return result

    def delete(self, row_ids: list[int]) -> None:
        if not row_ids:
            return
        placeholders = ",".join("?" for _ in row_ids)
        with self._lock:
            self._conn.execute(f"DELETE FROM spool WHERE id IN ({placeholders})", row_ids)
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) FROM spool")
            return int(cur.fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
