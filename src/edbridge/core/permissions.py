"""Permission model and scoped runtime contexts for plugins and interfaces."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from edbridge.core.events import InternalEvent

logger = logging.getLogger(__name__)


class Permission(StrEnum):
    """Capabilities that can be granted to a plugin or access interface."""

    TIMER_SPAWN = "timer.spawn"
    TIMER_MANAGE_ALL = "timer.manage_all"
    EVENT_PUBLISH = "event.publish"
    EVENT_SUBSCRIBE = "event.subscribe"
    EVENT_INGEST = "event.ingest"
    STATE_READ = "state.read"
    STATE_WRITE = "state.write"
    TARGET_READ = "target.read"
    TARGET_MANAGE = "target.manage"
    ROUTE_TRIGGER = "route.trigger"
    ROUTE_MANAGE = "route.manage"


class PermissionDeniedError(PermissionError):
    """Raised when a component calls an API without the required permission."""

    def __init__(self, owner_id: str, permission: Permission) -> None:
        self.owner_id = owner_id
        self.permission = permission
        super().__init__(f"Component '{owner_id}' lacks required permission '{permission.value}'")


class PermissionGuard:
    """Checks permissions for a single owner and logs denials."""

    def __init__(self, owner_id: str, permissions: Iterable[Permission]) -> None:
        self.owner_id = owner_id
        self._permissions = frozenset(permissions)

    @property
    def permissions(self) -> frozenset[Permission]:
        return self._permissions

    def has(self, permission: Permission) -> bool:
        return permission in self._permissions

    def require(self, permission: Permission) -> None:
        if permission not in self._permissions:
            logger.warning(
                "Permission denied: owner=%s permission=%s",
                self.owner_id,
                permission.value,
            )
            raise PermissionDeniedError(self.owner_id, permission)


class _StateBackend(Protocol):
    async def get_state(self, owner_id: str, key: str, default: Any = None) -> Any: ...
    async def set_state(self, owner_id: str, key: str, value: Any) -> None: ...
    async def delete_state(self, owner_id: str, key: str) -> None: ...
    async def list_state(self, owner_id: str) -> dict[str, Any]: ...
    async def is_event_seen(self, owner_id: str, event_id: str) -> bool: ...
    async def mark_event_seen(self, owner_id: str, event_id: str) -> None: ...
    async def get_posted_message(self, destination_id: str, update_key: str) -> str | None: ...
    async def set_posted_message(
        self, destination_id: str, update_key: str, external_message_id: str
    ) -> None: ...
    async def delete_posted_message(self, destination_id: str, update_key: str) -> None: ...


class _BusBackend(Protocol):
    async def publish(self, event: InternalEvent) -> None: ...
    def subscribe(
        self,
        pattern: str,
        handler: Callable[[InternalEvent], Awaitable[None]],
        *,
        owner_id: str,
    ) -> str: ...
    def unsubscribe(self, subscription_id: str) -> None: ...


class _TimerBackend(Protocol):
    def spawn_cron(
        self,
        owner_id: str,
        name: str,
        cron_expr: str,
        callback: Callable[[], Awaitable[None]],
        *,
        tz_name: str = "UTC",
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> Any: ...
    def spawn_interval(
        self,
        owner_id: str,
        name: str,
        seconds: float,
        callback: Callable[[], Awaitable[None]],
        *,
        run_immediately: bool = False,
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> Any: ...
    def spawn_oneshot(
        self,
        owner_id: str,
        name: str,
        callback: Callable[[], Awaitable[None]],
        *,
        delay_seconds: float | None = None,
        run_at: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any: ...
    def cancel(self, timer_id: str, *, owner_id: str | None = None) -> bool: ...
    def pause(self, timer_id: str, *, owner_id: str | None = None) -> bool: ...
    def resume(self, timer_id: str, *, owner_id: str | None = None) -> bool: ...
    async def fire_now(self, timer_id: str, *, owner_id: str | None = None) -> bool: ...
    def list_timers(self, *, owner_id: str | None = None) -> list[dict[str, Any]]: ...


class ScopedState:
    """Namespace-isolated, permission-checked view of StateStore."""

    def __init__(self, guard: PermissionGuard, backend: _StateBackend) -> None:
        self._guard = guard
        self._backend = backend

    async def get(self, key: str, default: Any = None) -> Any:
        self._guard.require(Permission.STATE_READ)
        return await self._backend.get_state(self._guard.owner_id, key, default)

    async def set(self, key: str, value: Any) -> None:
        self._guard.require(Permission.STATE_WRITE)
        await self._backend.set_state(self._guard.owner_id, key, value)

    async def delete(self, key: str) -> None:
        self._guard.require(Permission.STATE_WRITE)
        await self._backend.delete_state(self._guard.owner_id, key)

    async def list_all(self) -> dict[str, Any]:
        self._guard.require(Permission.STATE_READ)
        return await self._backend.list_state(self._guard.owner_id)

    async def is_event_seen(self, event_id: str) -> bool:
        self._guard.require(Permission.STATE_READ)
        return await self._backend.is_event_seen(self._guard.owner_id, event_id)

    async def mark_event_seen(self, event_id: str) -> None:
        self._guard.require(Permission.STATE_WRITE)
        await self._backend.mark_event_seen(self._guard.owner_id, event_id)

    async def get_posted_message(self, destination_id: str, update_key: str) -> str | None:
        self._guard.require(Permission.STATE_READ)
        return await self._backend.get_posted_message(destination_id, update_key)

    async def set_posted_message(
        self, destination_id: str, update_key: str, external_message_id: str
    ) -> None:
        self._guard.require(Permission.STATE_WRITE)
        await self._backend.set_posted_message(destination_id, update_key, external_message_id)

    async def delete_posted_message(self, destination_id: str, update_key: str) -> None:
        self._guard.require(Permission.STATE_WRITE)
        await self._backend.delete_posted_message(destination_id, update_key)


class ScopedEventBus:
    """Permission-checked and session-signed view of EventBus."""

    def __init__(
        self,
        guard: PermissionGuard,
        backend: _BusBackend,
        *,
        session_manager: Any = None,
        bus_session: Any = None,
    ) -> None:
        self._guard = guard
        self._backend = backend
        self._session_manager = session_manager
        self._bus_session = bus_session

    @property
    def session_id(self) -> str | None:
        """Return the ephemeral bus session identifier (never the signing key)."""
        return getattr(self._bus_session, "session_id", None)

    async def publish(self, event: InternalEvent) -> None:
        self._guard.require(Permission.EVENT_PUBLISH)
        if self._session_manager is not None and self._bus_session is not None:
            event = self._session_manager.sign_event(self._bus_session, event)
        await self._backend.publish(event)

    def subscribe(self, pattern: str, handler: Callable[[InternalEvent], Awaitable[None]]) -> str:
        self._guard.require(Permission.EVENT_SUBSCRIBE)
        return self._backend.subscribe(pattern, handler, owner_id=self._guard.owner_id)

    def unsubscribe(self, subscription_id: str) -> None:
        self._guard.require(Permission.EVENT_SUBSCRIBE)
        self._backend.unsubscribe(subscription_id)


class ScopedTimers:
    """Permission-checked handle for requesting and controlling Core timers."""

    def __init__(self, guard: PermissionGuard, backend: _TimerBackend) -> None:
        self._guard = guard
        self._backend = backend

    def _scope_owner(self) -> str | None:
        return None if self._guard.has(Permission.TIMER_MANAGE_ALL) else self._guard.owner_id

    def spawn_cron(
        self,
        name: str,
        cron_expr: str,
        callback: Callable[[], Awaitable[None]],
        *,
        tz_name: str = "UTC",
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.spawn_cron(
            self._guard.owner_id,
            name,
            cron_expr,
            callback,
            tz_name=tz_name,
            overlap_policy=overlap_policy,
            metadata=metadata,
        )

    def spawn_interval(
        self,
        name: str,
        seconds: float,
        callback: Callable[[], Awaitable[None]],
        *,
        run_immediately: bool = False,
        overlap_policy: str = "skip",
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.spawn_interval(
            self._guard.owner_id,
            name,
            seconds,
            callback,
            run_immediately=run_immediately,
            overlap_policy=overlap_policy,
            metadata=metadata,
        )

    def spawn_oneshot(
        self,
        name: str,
        callback: Callable[[], Awaitable[None]],
        *,
        delay_seconds: float | None = None,
        run_at: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.spawn_oneshot(
            self._guard.owner_id,
            name,
            callback,
            delay_seconds=delay_seconds,
            run_at=run_at,
            metadata=metadata,
        )

    def cancel(self, timer_id: str) -> bool:
        if not self._guard.has(Permission.TIMER_MANAGE_ALL):
            self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.cancel(timer_id, owner_id=self._scope_owner())

    def pause(self, timer_id: str) -> bool:
        if not self._guard.has(Permission.TIMER_MANAGE_ALL):
            self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.pause(timer_id, owner_id=self._scope_owner())

    def resume(self, timer_id: str) -> bool:
        if not self._guard.has(Permission.TIMER_MANAGE_ALL):
            self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.resume(timer_id, owner_id=self._scope_owner())

    async def fire_now(self, timer_id: str) -> bool:
        if not self._guard.has(Permission.TIMER_MANAGE_ALL):
            self._guard.require(Permission.TIMER_SPAWN)
        return await self._backend.fire_now(timer_id, owner_id=self._scope_owner())

    def list_timers(self) -> list[dict[str, Any]]:
        if not self._guard.has(Permission.TIMER_MANAGE_ALL):
            self._guard.require(Permission.TIMER_SPAWN)
        return self._backend.list_timers(owner_id=self._scope_owner())


@dataclass
class PluginContext:
    """Scoped runtime context injected into each initialized plugin."""

    plugin_id: str
    settings: dict[str, Any]
    guard: PermissionGuard
    state: ScopedState
    bus: ScopedEventBus
    timers: ScopedTimers
    logger: logging.Logger
    targets: Any = None
    network_policy: Any = None

    async def validate_url(self, url: str) -> str:
        """Validate an outbound URL against the Bridge's SSRF/network security policy."""
        from edbridge.core.net import validate_outbound_url

        return await validate_outbound_url(url, self.network_policy)


@dataclass
class InterfaceContext:
    """Scoped runtime context injected into each external access interface."""

    interface_id: str
    guard: PermissionGuard
    app: Any
    timers: ScopedTimers
    logger: logging.Logger
