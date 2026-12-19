"""Async queue-backed EventBus with wildcard subscriptions and fault isolation."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from edbridge.core.events import InternalEvent
from edbridge.core.security import SessionKeyManager, SignalSecurityError

logger = logging.getLogger(__name__)

EventHandler = Callable[[InternalEvent], Awaitable[None]]


@dataclass
class _Subscription:
    subscription_id: str
    owner_id: str
    pattern: str
    handler: EventHandler


class EventBus:
    """Decouples event producers from subscribers using an asyncio.Queue."""

    def __init__(
        self,
        maxsize: int = 0,
        sample_limit: int = 5,
        *,
        session_manager: SessionKeyManager | None = None,
        require_signed: bool = False,
    ) -> None:
        self._queue: asyncio.Queue[InternalEvent] = asyncio.Queue(maxsize=maxsize)
        self._subscriptions: dict[str, _Subscription] = {}
        self._samples: dict[str, deque[dict[str, Any]]] = {}
        self._sample_limit = sample_limit
        self._session_manager = session_manager
        self._require_signed = require_signed
        self.rejected_count: int = 0
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._dispatch_loop(), name="edbridge-eventbus")

    async def stop(self) -> None:
        self._running = False
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None

    async def publish(self, event: InternalEvent) -> None:
        if self._session_manager is not None:
            ok, reason = self._session_manager.verify_event(
                event, require_signed=self._require_signed
            )
            if not ok:
                self.rejected_count += 1
                logger.warning(
                    "Rejected EventBus signal '%s' (source=%s): %s",
                    event.event_type,
                    event.source_id,
                    reason,
                )
                raise SignalSecurityError(reason)
        buf = self._samples.get(event.event_type)
        if buf is None:
            buf = deque(maxlen=self._sample_limit)
            self._samples[event.event_type] = buf
        buf.append(event.model_dump(mode="json"))
        await self._queue.put(event)

    def get_samples(self, event_type: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """Return recent captured events per event_type for the Live Event Inspector."""
        if event_type is not None:
            return {event_type: list(self._samples.get(event_type, []))}
        return {k: list(v) for k, v in self._samples.items()}

    def subscribe(self, pattern: str, handler: EventHandler, *, owner_id: str) -> str:
        sub_id = str(uuid4())
        self._subscriptions[sub_id] = _Subscription(
            subscription_id=sub_id,
            owner_id=owner_id,
            pattern=pattern,
            handler=handler,
        )
        return sub_id

    def unsubscribe(self, subscription_id: str) -> None:
        self._subscriptions.pop(subscription_id, None)

    def unsubscribe_owner(self, owner_id: str) -> int:
        to_remove = [sid for sid, sub in self._subscriptions.items() if sub.owner_id == owner_id]
        for sid in to_remove:
            del self._subscriptions[sid]
        return len(to_remove)

    async def drain(self) -> None:
        """Wait until all currently queued events have been dispatched."""
        await self._queue.join()

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    async def _dispatch_loop(self) -> None:
        while self._running:
            event = await self._queue.get()
            try:
                matching = [
                    sub
                    for sub in list(self._subscriptions.values())
                    if fnmatch.fnmatchcase(event.event_type, sub.pattern)
                ]
                for sub in matching:
                    try:
                        await sub.handler(event)
                    except Exception:
                        logger.exception(
                            "EventBus subscriber error: owner=%s pattern=%s event_type=%s",
                            sub.owner_id,
                            sub.pattern,
                            event.event_type,
                        )
            finally:
                self._queue.task_done()
