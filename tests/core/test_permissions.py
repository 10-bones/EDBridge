"""Tests for permission checks and scoped runtime proxies."""

from typing import Any

import pytest

from edbridge.core.events import InternalEvent
from edbridge.core.permissions import (
    Permission,
    PermissionDeniedError,
    PermissionGuard,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)


class _DummyBus:
    def __init__(self) -> None:
        self.published: list[InternalEvent] = []

    async def publish(self, event: InternalEvent) -> None:
        self.published.append(event)

    def subscribe(self, pattern: str, handler: Any, *, owner_id: str) -> str:
        return f"{owner_id}:{pattern}"

    def unsubscribe(self, subscription_id: str) -> None:
        pass


class _DummyTimers:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def spawn_cron(self, owner_id: str, name: str, *args: Any, **kwargs: Any) -> str:
        self.calls.append(("cron", owner_id))
        return "t1"

    def spawn_interval(self, owner_id: str, name: str, *args: Any, **kwargs: Any) -> str:
        self.calls.append(("interval", owner_id))
        return "t2"

    def spawn_oneshot(self, owner_id: str, name: str, *args: Any, **kwargs: Any) -> str:
        self.calls.append(("oneshot", owner_id))
        return "t3"

    def cancel(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        self.calls.append(("cancel", str(owner_id)))
        return True

    def pause(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        return True

    def resume(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        return True

    async def fire_now(self, timer_id: str, *, owner_id: str | None = None) -> bool:
        return True

    def list_timers(self, *, owner_id: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("list", str(owner_id)))
        return []


async def _noop() -> None:
    pass


async def test_scoped_bus_enforces_permissions() -> None:
    bus = _DummyBus()
    scoped = ScopedEventBus(PermissionGuard("p1", [Permission.EVENT_SUBSCRIBE]), bus)

    with pytest.raises(PermissionDeniedError) as exc:
        await scoped.publish(InternalEvent(event_type="x", source_id="p1"))
    assert exc.value.permission == Permission.EVENT_PUBLISH

    async def handler(_: InternalEvent) -> None:
        pass

    assert scoped.subscribe("x.*", handler) == "p1:x.*"


def test_scoped_timers_enforce_and_scope_owner() -> None:
    backend = _DummyTimers()
    denied = ScopedTimers(PermissionGuard("p1", []), backend)
    with pytest.raises(PermissionDeniedError):
        denied.spawn_interval("tick", 5, _noop)

    allowed = ScopedTimers(PermissionGuard("p1", [Permission.TIMER_SPAWN]), backend)
    assert allowed.spawn_cron("tick", "0 * * * *", _noop) == "t1"
    allowed.list_timers()
    assert ("list", "p1") in backend.calls

    admin = ScopedTimers(PermissionGuard("http", [Permission.TIMER_MANAGE_ALL]), backend)
    admin.list_timers()
    assert ("list", "None") in backend.calls


async def test_scoped_state_isolates_owner_and_enforces_write(tmp_path: Any) -> None:
    from edbridge.core.state import StateStore

    store = StateStore(tmp_path / "test.db")
    await store.initialize()
    try:
        reader = ScopedState(PermissionGuard("a", [Permission.STATE_READ]), store)
        writer_a = ScopedState(
            PermissionGuard("a", [Permission.STATE_READ, Permission.STATE_WRITE]), store
        )
        writer_b = ScopedState(
            PermissionGuard("b", [Permission.STATE_READ, Permission.STATE_WRITE]), store
        )

        with pytest.raises(PermissionDeniedError):
            await reader.set("k", 1)

        await writer_a.set("k", {"v": 1})
        await writer_b.set("k", {"v": 2})

        assert await reader.get("k") == {"v": 1}
        assert await writer_b.get("k") == {"v": 2}
    finally:
        await store.close()
