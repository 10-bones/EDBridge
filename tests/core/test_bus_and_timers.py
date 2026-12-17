"""Tests for EventBus and centralized TimerService."""

import asyncio

import pytest

from edbridge.core.bus import EventBus
from edbridge.core.events import InternalEvent
from edbridge.core.timers import TimerService


async def test_event_bus_wildcards_and_fault_isolation() -> None:
    bus = EventBus()
    await bus.start()
    seen: list[str] = []

    async def broken(_: InternalEvent) -> None:
        raise RuntimeError("boom")

    async def healthy(event: InternalEvent) -> None:
        seen.append(event.event_type)

    bus.subscribe("demo.*", broken, owner_id="bad")
    bus.subscribe("demo.*", healthy, owner_id="good")

    await bus.publish(InternalEvent(event_type="demo.a", source_id="s"))
    await bus.publish(InternalEvent(event_type="other.b", source_id="s"))
    await bus.drain()

    assert seen == ["demo.a"]

    assert bus.unsubscribe_owner("good") == 1
    await bus.publish(InternalEvent(event_type="demo.c", source_id="s"))
    await bus.drain()
    assert seen == ["demo.a"]

    await bus.stop()


async def test_timer_service_interval_oneshot_cron_and_cleanup() -> None:
    timers = TimerService()
    fired: list[str] = []
    done = asyncio.Event()

    async def on_oneshot() -> None:
        fired.append("one")
        done.set()

    async def on_interval() -> None:
        fired.append("int")

    timers.spawn_oneshot("p1", "once", on_oneshot, delay_seconds=0.02)
    await asyncio.wait_for(done.wait(), timeout=2.0)
    assert "one" in fired

    tid = timers.spawn_interval("p1", "tick", 10.0, on_interval, run_immediately=False)
    assert len(timers.list_timers(owner_id="p1")) == 1
    assert await timers.fire_now(tid, owner_id="p1")
    assert fired.count("int") == 1

    # Another owner cannot cancel p1's timer
    assert not timers.cancel(tid, owner_id="p2")
    assert len(timers.list_timers(owner_id="p1")) == 1

    # Cron validation
    cron_id = timers.spawn_cron("p2", "hourly", "0 * * * *", on_interval)
    assert any(t["timer_id"] == cron_id and t["next_run_at"] for t in timers.list_timers())

    with pytest.raises(ValueError):
        timers.spawn_cron("p2", "bad", "not a cron", on_interval)

    assert timers.cancel_owner("p1") == 1
    assert timers.list_timers(owner_id="p1") == []

    await timers.stop_all()
    assert timers.list_timers() == []
