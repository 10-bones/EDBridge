"""Async queue-backed EventBus with bounded concurrency, timeouts, and fault isolation."""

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
    """Decouples event producers from subscribers using a bounded-concurrency asyncio.Queue."""

    def __init__(
        self,
        maxsize: int = 10_000,
        sample_limit: int = 5,
        *,
        max_sample_types: int = 256,
        session_manager: SessionKeyManager | None = None,
        require_signed: bool = False,
        max_concurrency: int = 16,
        handler_timeout_seconds: float | None = 30.0,
    ) -> None:
        self._queue: asyncio.Queue[InternalEvent] = asyncio.Queue(maxsize=maxsize)
        self._subscriptions: dict[str, _Subscription] = {}
        self._samples: dict[str, deque[dict[str, Any]]] = {}
        self._observers: list[Callable[[dict[str, Any]], None]] = []
        self._sample_limit = sample_limit
        self._max_sample_types = max(1, int(max_sample_types))
        self._session_manager = session_manager
        self._require_signed = require_signed
        self._max_concurrency = max(1, int(max_concurrency))
        self._handler_timeout = (
            float(handler_timeout_seconds)
            if handler_timeout_seconds is not None and handler_timeout_seconds > 0
            else None
        )
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._inflight: set[asyncio.Task[None]] = set()
        self._inflight_events: dict[asyncio.Task[None], InternalEvent] = {}
        self._blocked_put_tasks: set[asyncio.Task[None]] = set()
        self._current_dispatch_event: InternalEvent | None = None
        self.rejected_count: int = 0
        self.timeout_count: int = 0
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False
        self._accepting = True
        self._undelivered_on_stop: list[InternalEvent] = []

    def configure(
        self,
        *,
        require_signed: bool | None = None,
        max_concurrency: int | None = None,
        handler_timeout_seconds: float | None = None,
    ) -> None:
        """Update runtime dispatch controls (used during hot-reload)."""
        if require_signed is not None:
            self._require_signed = require_signed
        if max_concurrency is not None:
            new_limit = max(1, int(max_concurrency))
            if new_limit != self._max_concurrency:
                self._max_concurrency = new_limit
                self._semaphore = asyncio.Semaphore(new_limit)
        if handler_timeout_seconds is not None:
            self._handler_timeout = (
                float(handler_timeout_seconds) if handler_timeout_seconds > 0 else None
            )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._accepting = True
        self._undelivered_on_stop.clear()
        self._worker_task = asyncio.create_task(self._dispatch_loop(), name="edbridge-eventbus")

    @property
    def accepting(self) -> bool:
        """Whether ``publish()`` is currently accepting new events."""
        return self._accepting

    @property
    def undelivered_events(self) -> list[InternalEvent]:
        """Events accepted before ``stop()`` that did not finish before the drain deadline."""
        return list(self._undelivered_on_stop)

    async def stop(self, *, drain_timeout: float = 5.0) -> list[InternalEvent]:
        """Close admission, drain accepted events up to drain_timeout, and return undelivered."""
        # Close admission immediately and abort any blocked publishers waiting on a full queue
        # before draining, so no publisher can slip an event in after shutdown begins.
        self._accepting = False
        if self._blocked_put_tasks:
            blocked = list(self._blocked_put_tasks)
            for put_task in blocked:
                if not put_task.done():
                    put_task.cancel()
            await asyncio.gather(*blocked, return_exceptions=True)

        timeout = max(0.0, float(drain_timeout))
        if (
            self._running
            and self._worker_task is not None
            and not self._worker_task.done()
            and timeout > 0
        ):
            try:
                await asyncio.wait_for(self.drain(), timeout=timeout)
            except TimeoutError:
                logger.warning(
                    "EventBus drain timed out after %.1fs (pending=%d, inflight=%d)",
                    timeout,
                    self._queue.qsize(),
                    len(self._inflight),
                )

        self._running = False
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None

        undelivered: list[InternalEvent] = []
        seen_ids: set[str] = set()

        def _record_undelivered(ev: InternalEvent) -> None:
            if ev.event_id not in seen_ids:
                seen_ids.add(ev.event_id)
                undelivered.append(ev)

        if self._inflight:
            pending = list(self._inflight)
            done, still_pending = await asyncio.wait(
                pending, timeout=max(0.05, min(timeout or 0.1, 0.5))
            )
            for task in still_pending:
                ev = self._inflight_events.get(task)
                if ev is not None:
                    _record_undelivered(ev)
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(Exception):
                    task.result()

        if self._current_dispatch_event is not None:
            _record_undelivered(self._current_dispatch_event)
            self._current_dispatch_event = None

        while True:
            try:
                queued_ev = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            _record_undelivered(queued_ev)
            with contextlib.suppress(ValueError):
                self._queue.task_done()

        self._undelivered_on_stop = undelivered
        if undelivered:
            logger.warning(
                "EventBus stopped with %d undelivered accepted event(s)", len(undelivered)
            )
        return list(undelivered)

    async def publish(self, event: InternalEvent) -> None:
        if not self._accepting:
            raise RuntimeError("EventBus is stopped and no longer accepting events")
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
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            if not self._accepting:
                raise RuntimeError("EventBus is stopped and no longer accepting events") from None
            put_task: asyncio.Task[None] = asyncio.create_task(
                self._queue.put(event), name="edbridge-eventbus-put"
            )
            self._blocked_put_tasks.add(put_task)
            try:
                await put_task
            except asyncio.CancelledError:
                if not self._accepting:
                    raise RuntimeError(
                        "EventBus is stopped and no longer accepting events"
                    ) from None
                raise
            finally:
                self._blocked_put_tasks.discard(put_task)
                if not put_task.done():
                    put_task.cancel()

        buf = self._samples.get(event.event_type)
        if buf is None:
            while len(self._samples) >= self._max_sample_types:
                self._samples.pop(next(iter(self._samples)), None)
            buf = deque(maxlen=self._sample_limit)
            self._samples[event.event_type] = buf
        dumped = event.model_dump(mode="json")
        buf.append(dumped)
        for obs in list(self._observers):
            try:
                obs(dumped)
            except Exception:
                logger.debug("EventBus observer raised an error", exc_info=True)

    def add_observer(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Register a non-blocking synchronous observer invoked when events are published."""
        if callback not in self._observers:
            self._observers.append(callback)

    def remove_observer(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Unregister a previously added observer."""
        with contextlib.suppress(ValueError):
            self._observers.remove(callback)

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
        """Wait until all currently queued events and their spawned handlers have finished."""
        await self._queue.join()
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    @property
    def inflight_count(self) -> int:
        return len(self._inflight)

    async def _run_subscriber(
        self,
        sub: _Subscription,
        event: InternalEvent,
        sem: asyncio.Semaphore,
        on_done: Callable[[], None],
    ) -> None:
        try:
            if self._handler_timeout is not None:
                await asyncio.wait_for(sub.handler(event), timeout=self._handler_timeout)
            else:
                await sub.handler(event)
        except TimeoutError:
            self.timeout_count += 1
            logger.warning(
                "EventBus subscriber timed out after %.1fs: owner=%s pattern=%s event_type=%s",
                self._handler_timeout,
                sub.owner_id,
                sub.pattern,
                event.event_type,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "EventBus subscriber error: owner=%s pattern=%s event_type=%s",
                sub.owner_id,
                sub.pattern,
                event.event_type,
            )
        finally:
            sem.release()
            on_done()

    async def _dispatch_loop(self) -> None:
        while self._running:
            event = await self._queue.get()
            matching = [
                sub
                for sub in list(self._subscriptions.values())
                if fnmatch.fnmatchcase(event.event_type, sub.pattern)
            ]
            if not matching:
                self._queue.task_done()
                continue

            # Track remaining handlers for this event so queue.task_done() fires
            # only after all matching subscribers complete (making drain() exact).
            remaining = [len(matching)]
            done_called = [False]

            def _finish_one(
                rem: list[int] = remaining, flag: list[bool] = done_called
            ) -> None:
                rem[0] -= 1
                if rem[0] <= 0 and not flag[0]:
                    flag[0] = True
                    self._queue.task_done()

            spawned = 0
            self._current_dispatch_event = event
            try:
                for sub in matching:
                    sem = self._semaphore
                    await sem.acquire()
                    task = asyncio.create_task(
                        self._run_subscriber(sub, event, sem, _finish_one),
                        name=f"edbridge-bus:{sub.owner_id}",
                    )
                    self._inflight.add(task)
                    self._inflight_events[task] = event

                    def _cleanup_task(t: asyncio.Task[None]) -> None:
                        self._inflight.discard(t)
                        self._inflight_events.pop(t, None)

                    task.add_done_callback(_cleanup_task)
                    spawned += 1
                self._current_dispatch_event = None
            except asyncio.CancelledError:
                unspawned = len(matching) - spawned
                if unspawned > 0:
                    remaining[0] -= unspawned
                    if remaining[0] <= 0 and not done_called[0]:
                        done_called[0] = True
                        self._queue.task_done()
                raise
