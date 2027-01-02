"""Live SSE event stream, samples, and entity listing REST routes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import aiohttp
from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User, allowed_targets_for_user, role_at_least
from edbridge.core.stream import format_sse_frame


def register_stream_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    session_cookie: str,
    resolve_user: Callable[[web.Request], Awaitable[User | None]],
    require: Callable[[web.Request, Role], Awaitable[User | web.Response]],
    session_stream_key: Callable[[str], str],
) -> None:
    """Register SSE stream, sample inspector, and entity discovery routes."""

    def _is_event_target_allowed(raw_target: Any, allowed_targets: set[str]) -> bool:
        return isinstance(raw_target, str) and bool(raw_target) and raw_target in allowed_targets

    async def handle_samples(request: web.Request) -> web.Response:
        res = await require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        ev_type = request.query.get("event_type")
        samples = bridge.get_event_samples(ev_type)
        if not res.is_admin():
            allowed_t = allowed_targets_for_user(res, bridge.config)
            filtered: dict[str, list[dict[str, Any]]] = {}
            for k, items in samples.items():
                kept = [
                    ev
                    for ev in items
                    if isinstance(ev, dict)
                    and _is_event_target_allowed(ev.get("target_id"), allowed_t)
                ]
                if kept:
                    filtered[k] = kept
            samples = filtered
        return web.json_response({"samples": samples})

    async def handle_stream(request: web.Request) -> web.StreamResponse:
        from edbridge.interfaces.http.studio_routes import resolve_request_user_with_source

        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        _, auth_source = await resolve_request_user_with_source(
            request, bridge, bridge.config.interfaces.http.api_token or ""
        )
        skey = session_stream_key(request.cookies.get(session_cookie, ""))
        try:
            sub = bridge.stream_hub.subscribe(
                user_id=user.user_id,
                session_key=skey,
                auth_source=auth_source or "",
            )
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=503)

        can_view_events = role_at_least(user.role, Role.OPERATOR)
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        write_timeout = 10.0

        async def _write(payload: bytes) -> None:
            await asyncio.wait_for(resp.write(payload), timeout=write_timeout)

        try:
            await resp.prepare(request)
            await _write(
                format_sse_frame(
                    "connected",
                    {
                        "role": user.role.value,
                        "can_view_events": can_view_events,
                        "server_time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    },
                )
            )
            loop = asyncio.get_running_loop()
            last_auth_check = loop.time()
            last_write = last_auth_check
            auth_check_interval = min(15.0, max(0.05, bridge.stream_hub.keepalive_seconds))

            original_user_id = user.user_id

            async def _revalidate_user() -> bool:
                nonlocal user, can_view_events, last_auth_check
                fresh = await resolve_user(request)
                last_auth_check = loop.time()
                if (
                    fresh is None
                    or fresh.disabled
                    or fresh.user_id != original_user_id
                    or not role_at_least(fresh.role, Role.MEMBER)
                ):
                    return False
                user = fresh
                can_view_events = role_at_least(user.role, Role.OPERATOR)
                return True

            while not sub.closed:
                now = loop.time()
                if now - last_auth_check >= auth_check_interval:
                    if not await _revalidate_user():
                        break
                    now = loop.time()
                next_keepalive = max(0.05, bridge.stream_hub.keepalive_seconds - (now - last_write))
                next_auth = max(0.05, auth_check_interval - (now - last_auth_check))
                wait_s = min(next_keepalive, next_auth)
                try:
                    msg = await asyncio.wait_for(sub.queue.get(), timeout=wait_s)
                except TimeoutError:
                    if not await _revalidate_user():
                        break
                    now = loop.time()
                    if now - last_write >= bridge.stream_hub.keepalive_seconds:
                        await _write(b": keepalive\n\n")
                        last_write = loop.time()
                    continue
                if msg is None:
                    break
                if (
                    loop.time() - last_auth_check >= auth_check_interval
                    and not await _revalidate_user()
                ):
                    break

                ev_name = str(msg.get("event") or "message")
                ev_data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
                ev_id = str(msg.get("id") or "")
                if ev_name == "event":
                    allow_raw = False
                    if user.is_admin():
                        allow_raw = True
                    elif can_view_events:
                        allowed_t = allowed_targets_for_user(user, bridge.config)
                        allow_raw = _is_event_target_allowed(ev_data.get("target_id"), allowed_t)
                    if not allow_raw:
                        # Redact inaccessible raw event payloads while keeping Dashboard live
                        await _write(
                            format_sse_frame(
                                "refresh",
                                {
                                    "areas": ["status", "history"],
                                    "reason": "event",
                                    "timestamp": ev_data.get("timestamp", ""),
                                },
                                event_id=ev_id or None,
                            )
                        )
                    else:
                        await _write(
                            format_sse_frame(ev_name, ev_data, event_id=ev_id or None)
                        )
                elif ev_name == "refresh" and not user.is_admin():
                    raw_reason = str(ev_data.get("reason") or "")
                    safe_reason = (
                        raw_reason.split(":", 1)[0] if ":" in raw_reason else raw_reason
                    )
                    sanitized = {
                        **ev_data,
                        "reason": safe_reason,
                    }
                    await _write(
                        format_sse_frame("refresh", sanitized, event_id=ev_id or None)
                    )
                else:
                    await _write(
                        format_sse_frame(ev_name, ev_data, event_id=ev_id or None)
                    )
                last_write = loop.time()
        except (
            asyncio.CancelledError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            RuntimeError,
            aiohttp.ClientConnectionError,
        ):
            pass
        finally:
            sub.close()
        return resp

    async def handle_entities(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        etype = request.query.get("entity_type")
        rows = await bridge.state.list_entity_states(etype)
        if not res.is_admin():
            allowed_t = allowed_targets_for_user(res, bridge.config)
            rows = [
                r
                for r in rows
                if isinstance(r, dict)
                and (
                    str(r.get("target_id") or "") in allowed_t
                    or str((r.get("state") or {}).get("target_id") or "") in allowed_t
                )
            ]
        return web.json_response({"entities": rows})

    async def _close_sse_on_shutdown(_app: web.Application) -> None:
        bridge.stream_hub.close_all()

    app.router.add_get("/api/v1/samples", handle_samples)
    app.router.add_get("/api/v1/stream", handle_stream)
    app.router.add_get("/api/v1/entities", handle_entities)
    app.on_shutdown.append(_close_sse_on_shutdown)
