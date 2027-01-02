"""Bounded in-memory Server-Sent Events (SSE) fan-out hub for Web Studio live updates."""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

DEFAULT_MAX_CLIENTS = 32
DEFAULT_MAX_CLIENTS_PER_USER = 6
DEFAULT_QUEUE_MAXSIZE = 100
DEFAULT_KEEPALIVE_SECONDS = 20.0


def format_sse_frame(
    event_name: str,
    data: dict[str, Any],
    *,
    event_id: str | None = None,
) -> bytes:
    """Encode an SSE frame (``event:`` + single-line JSON ``data:``) as UTF-8 bytes."""
    clean_event = (event_name or "message").replace("\r", "").replace("\n", "").strip()
    payload = json.dumps(data, separators=(",", ":"), default=str)
    lines: list[str] = []
    if event_id:
        clean_id = str(event_id).replace("\r", "").replace("\n", "")
        lines.append(f"id: {clean_id}")
    if clean_event:
        lines.append(f"event: {clean_event}")
    lines.append(f"data: {payload}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


@dataclass
class StreamSubscription:
    """Handle for one connected SSE client."""

    client_id: str
    queue: asyncio.Queue[dict[str, Any] | None]
    _hub: StreamHub
    user_id: str = ""
    session_key: str = ""
    auth_source: str = ""
    closed: bool = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._hub._unsubscribe(self.client_id)


class StreamHub:
    """Non-blocking fan-out broker for live Studio SSE notifications.

    Slow consumers drop their oldest queued messages so SSE clients can never
    backpressure ``EventBus`` or ``Pipeline``.
    """

    def __init__(
        self,
        *,
        max_clients: int = DEFAULT_MAX_CLIENTS,
        max_clients_per_user: int = DEFAULT_MAX_CLIENTS_PER_USER,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        keepalive_seconds: float = DEFAULT_KEEPALIVE_SECONDS,
    ) -> None:
        self._max_clients = max(1, int(max_clients))
        self._max_clients_per_user = max(1, min(int(max_clients_per_user), self._max_clients))
        self._queue_maxsize = max(1, int(queue_maxsize))
        self.keepalive_seconds = max(0.05, float(keepalive_seconds))
        self._subscribers: dict[str, StreamSubscription] = {}
        self._seq: int = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def max_clients(self) -> int:
        return self._max_clients

    @property
    def max_clients_per_user(self) -> int:
        return self._max_clients_per_user

    def subscribe(
        self,
        client_id: str | None = None,
        *,
        user_id: str = "",
        session_key: str = "",
        auth_source: str = "",
    ) -> StreamSubscription:
        """Register a new SSE subscriber or raise ``RuntimeError`` when at capacity."""
        if len(self._subscribers) >= self._max_clients:
            raise RuntimeError(
                f"Maximum concurrent SSE stream connections reached ({self._max_clients})"
            )
        uid = (user_id or "").strip()
        if uid:
            user_count = sum(
                1 for sub in self._subscribers.values() if not sub.closed and sub.user_id == uid
            )
            if user_count >= self._max_clients_per_user:
                raise RuntimeError(
                    "Maximum concurrent SSE stream connections reached for user "
                    f"({self._max_clients_per_user})"
                )
        cid = client_id or uuid4().hex
        sub = StreamSubscription(
            client_id=cid,
            queue=asyncio.Queue(maxsize=self._queue_maxsize),
            _hub=self,
            user_id=uid,
            session_key=(session_key or "").strip(),
            auth_source=(auth_source or "").strip(),
        )
        self._subscribers[cid] = sub
        return sub

    def _unsubscribe(self, client_id: str) -> None:
        self._subscribers.pop(client_id, None)

    def publish(self, event_name: str, data: dict[str, Any]) -> int:
        """Broadcast an SSE notification without blocking; drops oldest on full client queues."""
        if not self._subscribers:
            return 0
        self._seq += 1
        msg = {
            "id": str(self._seq),
            "event": event_name,
            "data": data,
        }
        delivered = 0
        for sub in list(self._subscribers.values()):
            if sub.closed:
                continue
            if sub.queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    sub.queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                sub.queue.put_nowait(msg)
                delivered += 1
        return delivered

    @staticmethod
    def _signal_close(sub: StreamSubscription) -> None:
        sub.closed = True
        if sub.queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                sub.queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            sub.queue.put_nowait(None)

    def close_user(self, user_id: str) -> int:
        """Terminate all active SSE streams belonging to ``user_id``."""
        uid = (user_id or "").strip()
        if not uid:
            return 0
        targets = [sub for sub in list(self._subscribers.values()) if sub.user_id == uid]
        for sub in targets:
            self._subscribers.pop(sub.client_id, None)
            self._signal_close(sub)
        return len(targets)

    def close_user_prefix(self, prefix: str) -> int:
        """Terminate all active SSE streams whose ``user_id`` starts with ``prefix``."""
        if not prefix:
            return 0
        targets = [
            sub for sub in list(self._subscribers.values()) if sub.user_id.startswith(prefix)
        ]
        for sub in targets:
            self._subscribers.pop(sub.client_id, None)
            self._signal_close(sub)
        return len(targets)

    def close_auth_source(self, auth_source: str) -> int:
        """Terminate all active SSE streams authenticated via ``auth_source``."""
        src = (auth_source or "").strip()
        if not src:
            return 0
        targets = [sub for sub in list(self._subscribers.values()) if sub.auth_source == src]
        for sub in targets:
            self._subscribers.pop(sub.client_id, None)
            self._signal_close(sub)
        return len(targets)

    def close_session(self, session_key: str) -> int:
        """Terminate all active SSE streams bound to ``session_key``."""
        skey = (session_key or "").strip()
        if not skey:
            return 0
        targets = [sub for sub in list(self._subscribers.values()) if sub.session_key == skey]
        for sub in targets:
            self._subscribers.pop(sub.client_id, None)
            self._signal_close(sub)
        return len(targets)

    def close_all(self) -> None:
        """Signal all connected SSE streams to terminate immediately (used on shutdown)."""
        subs = list(self._subscribers.values())
        self._subscribers.clear()
        for sub in subs:
            self._signal_close(sub)
