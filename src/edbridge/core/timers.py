"""Centralized Core TimerService supporting permissioned cron, interval, and oneshot spawns."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from croniter import croniter

logger = logging.getLogger(__name__)

TimerCallback = Callable[[], Awaitable[None]]
TimerKind = Literal["cron", "interval", "oneshot"]
TimerState = Literal["active", "paused", "running", "cancelled", "completed"]


@dataclass
class TimerRecord:
    timer_id: str
    owner_id: str
    name: str
    kind: TimerKind
    schedule_spec: str
    callback: TimerCallback
    tz_name: str = "UTC"
    overlap_policy: str = "skip"
    interval_seconds: float | None = None
    run_immediately: bool = False
    state: TimerState = "active"
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_error: str | None = None
    run_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    _task: asyncio.Task[None] | None = field(default=None, repr=False)
    _in_flight: bool = field(default=False, repr=False)
    _resume_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timer_id": self.timer_id,
            "owner_id": self.owner_id,
            "name": self.name,
            "kind": self.kind,
            "schedule_spec": self.schedule_spec,
            "tz_name": self.tz_name,
            "overlap_policy": self.overlap_policy,
            "state": self.state,
            "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "last_error": self.last_error,
            "run_count": self.run_count,
            "metadata": self.metadata,
        }


class TimerService:
    """Manages all cron, interval, and oneshot timers requested by core/plugins/interfaces."""

    def __init__(self) -> None:
        self._timers: dict[str, TimerRecord] = {}

    def spawn_cron(
        self,
        owner_id: str,
        name: str,
        cron_expr: str,
        callback: TimerCallback,
        *,
        tz_name: str = "UTC",
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        # Validate cron expression & timezone up front
        tz = ZoneInfo(tz_name)
        now = datetime.now(tz)
        first = croniter(cron_expr, now).get_next(datetime)
        record = TimerRecord(
            timer_id=str(uuid4()),
            owner_id=owner_id,
            name=name,
            kind="cron",
            schedule_spec=cron_expr,
            callback=callback,
            tz_name=tz_name,
            overlap_policy=overlap_policy,
            next_run_at=first.astimezone(UTC),
            metadata=dict(metadata or {}),
        )
        record._resume_event.set()
        self._timers[record.timer_id] = record
        record._task = asyncio.create_task(
            self._run_loop(record), name=f"timer:{owner_id}:{name}"
        )
        return record.timer_id

    def spawn_interval(
        self,
        owner_id: str,
        name: str,
        seconds: float,
        callback: TimerCallback,
        *,
        run_immediately: bool = False,
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        if seconds <= 0:
            raise ValueError("Interval seconds must be > 0")
        now = datetime.now(UTC)
        first = now if run_immediately else now + timedelta(seconds=seconds)
        record = TimerRecord(
            timer_id=str(uuid4()),
            owner_id=owner_id,
            name=name,
            kind="interval",
            schedule_spec=f"every {seconds}s",
            callback=callback,
            interval_seconds=seconds,
            run_immediately=run_immediately,
            overlap_policy=overlap_policy,
            next_run_at=first,
            metadata=dict(metadata or {}),
        )
        record._resume_event.set()
        self._timers[record.timer_id] = record
        record._task = asyncio.create_task(
            self._run_loop(record), name=f"timer:{owner_id}:{name}"
        )
        return record.timer_id

    def spawn_oneshot(
        self,
        owner_id: str,
        name: str,
        callback: TimerCallback,
        *,
        delay_seconds: float | None = None,
        run_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        now = datetime.now(UTC)
        if delay_seconds is not None:
            if delay_seconds < 0:
                raise ValueError("delay_seconds must be >= 0")
            target_time = now + timedelta(seconds=delay_seconds)
            spec = f"in {delay_seconds}s"
        elif run_at is not None:
            target_time = run_at.astimezone(UTC)
            spec = f"at {target_time.isoformat()}"
        else:
            raise ValueError("spawn_oneshot requires either 'delay_seconds' or 'run_at'")

        record = TimerRecord(
            timer_id=str(uuid4()),
            owner_id=owner_id,
            name=name,
            kind="oneshot",
            schedule_spec=spec,
            callback=callback,
            next_run_at=target_time,
            metadata=dict(metadata or {}),
        )
        record._resume_event.set()
        self._timers[record.timer_id] = record
        record._task = asyncio.create_task(
            self._run_loop(record), name=f"timer:{owner_id}:{name}"
        )
        return record.timer_id

    def _get_owned(self, timer_id: str, owner_id: str | None) -> TimerRecord | None:
        record = self._timers.get(timer_id)
        if record is None:
            return None
        if owner_id is not None and record.owner_id != owner_id:
            return None
        return record

    def pause(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        record = self._get_owned(timer_id, owner_id)
        if record is None or record.state in ("cancelled", "completed"):
            return False
        record.state = "paused"
        record._resume_event.clear()
        return True

    def resume(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        record = self._get_owned(timer_id, owner_id)
        if record is None or record.state != "paused":
            return False
        record.state = "active"
        record._resume_event.set()
        return True

    def cancel(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        record = self._get_owned(timer_id, owner_id)
        if record is None:
            return False
        record.state = "cancelled"
        record.next_run_at = None
        if record._task is not None and not record._task.done():
            record._task.cancel()
        self._timers.pop(timer_id, None)
        return True

    def cancel_owner(self, owner_id: str) -> int:
        ids = [tid for tid, rec in list(self._timers.items()) if rec.owner_id == owner_id]
        for tid in ids:
            self.cancel(tid)
        return len(ids)

    async def fire_now(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        record = self._get_owned(timer_id, owner_id)
        if record is None or record.state in ("cancelled", "completed"):
            return False
        await self._invoke(record)
        return True

    def list_timers(self, *, owner_id: str | None = None) -> list[dict[str, Any]]:
        records = list(self._timers.values())
        if owner_id is not None:
            records = [r for r in records if r.owner_id == owner_id]
        return [r.to_dict() for r in records]

    async def stop_all(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for record in list(self._timers.values()):
            record.state = "cancelled"
            if record._task is not None and not record._task.done():
                record._task.cancel()
                tasks.append(record._task)
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._timers.clear()

    async def _run_loop(self, record: TimerRecord) -> None:
        try:
            while record.state not in ("cancelled", "completed"):
                await record._resume_event.wait()
                if record.state in ("cancelled", "completed"):
                    break
                if record.next_run_at is None:
                    break
                delay = (record.next_run_at - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    await asyncio.sleep(delay)
                if record.state == "paused":
                    continue
                if record.state in ("cancelled", "completed"):
                    break

                await self._invoke(record)

                if record.kind == "oneshot":
                    record.state = "completed"
                    record.next_run_at = None
                    self._timers.pop(record.timer_id, None)
                    break

                now_utc = datetime.now(UTC)
                if record.kind == "interval" and record.interval_seconds is not None:
                    record.next_run_at = now_utc + timedelta(seconds=record.interval_seconds)
                elif record.kind == "cron":
                    tz = ZoneInfo(record.tz_name)
                    nxt = croniter(record.schedule_spec, now_utc.astimezone(tz)).get_next(datetime)
                    record.next_run_at = nxt.astimezone(UTC)
        except asyncio.CancelledError:
            record.state = "cancelled"
            raise

    async def _invoke(self, record: TimerRecord) -> None:
        if record._in_flight and record.overlap_policy == "skip":
            logger.debug("Skipping overlapping timer fire: %s", record.name)
            return
        record._in_flight = True
        prev_state = record.state
        record.state = "running"
        try:
            await record.callback()
            record.last_error = None
            record.run_count += 1
        except Exception as exc:
            record.last_error = str(exc)
            logger.exception(
                "Timer callback failed: owner=%s name=%s", record.owner_id, record.name
            )
        finally:
            record.last_run_at = datetime.now(UTC)
            record._in_flight = False
            if record.state == "running":
                record.state = "active" if prev_state != "paused" else "paused"
