"""Tests for StreamHub and authenticated GET /api/v1/stream SSE live updates."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
)
from edbridge.core.events import InternalEvent
from edbridge.core.stream import StreamHub, format_sse_frame
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE
from edbridge.plugins import get_core_plugins


async def _read_next_sse_event(resp: Any, *, timeout: float = 3.0) -> tuple[str, dict[str, Any]]:
    """Read lines from an aiohttp ClientResponse until a complete SSE event frame arrives."""
    event_name = "message"
    data_lines: list[str] = []
    while True:
        raw_line = await asyncio.wait_for(resp.content.readline(), timeout=timeout)
        if not raw_line:
            raise EOFError("SSE stream closed before complete event")
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if line == "":
            if data_lines:
                return event_name, json.loads("\n".join(data_lines))
            event_name = "message"
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())


def test_stream_hub_drops_oldest_and_enforces_max_clients() -> None:
    hub = StreamHub(max_clients=2, queue_maxsize=2)
    s1 = hub.subscribe("c1")
    s2 = hub.subscribe("c2")
    assert hub.subscriber_count == 2

    with pytest.raises(RuntimeError, match="Maximum concurrent SSE"):
        hub.subscribe("c3")

    # Overflow queue (maxsize=2) -> oldest ("1") dropped, newest ("2", "3") retained
    hub.publish("refresh", {"n": 1})
    hub.publish("refresh", {"n": 2})
    hub.publish("refresh", {"n": 3})

    m1 = s1.queue.get_nowait()
    m2 = s1.queue.get_nowait()
    assert m1 is not None and m1["data"]["n"] == 2
    assert m2 is not None and m2["data"]["n"] == 3

    hub.close_all()
    assert hub.subscriber_count == 0
    assert s1.queue.get_nowait() is None
    # s2 queue was full with 2 items; close_all drops oldest and puts None sentinel
    drained = [s2.queue.get_nowait() for _ in range(s2.queue.qsize())]
    assert drained[-1] is None


def test_format_sse_frame_sanitizes_newlines() -> None:
    raw = format_sse_frame("refresh\nfake", {"ok": True}, event_id="7").decode("utf-8")
    assert raw.startswith("id: 7\nevent: refreshfake\ndata: ")
    assert raw.endswith("\n\n")


@pytest.mark.asyncio
async def test_sse_stream_auth_live_events_and_rbac_redaction(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db"), require_signed_bus=False),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=False,
    )
    bridge.stream_hub.keepalive_seconds = 0.2
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        admin = await bridge.auth.create_user("admin", "StrongPass123!", role=Role.ADMIN)
        member = await bridge.auth.create_user("member", "StrongPass123!", role=Role.MEMBER)
        admin_tok = await bridge.auth.create_session(admin.user_id)
        member_tok = await bridge.auth.create_session(member.user_id)

        web_app = create_web_app(bridge)
        async with TestClient(TestServer(web_app)) as client:
            # 1) Unauthenticated client gets 401
            r_unauth = await client.get("/api/v1/stream")
            assert r_unauth.status == 401

            # 2) Admin receives connected + full live EventBus event + refresh signals
            async with client.get(
                "/api/v1/stream", cookies={SESSION_COOKIE: admin_tok}
            ) as admin_resp:
                assert admin_resp.status == 200
                assert "text/event-stream" in admin_resp.headers.get("Content-Type", "")
                ev_name, data = await _read_next_sse_event(admin_resp)
                assert ev_name == "connected"
                assert data["role"] == "admin"
                assert data["can_view_events"] is True

                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.ping",
                        source_id="test_src",
                        data={"secret_metric": 42},
                    )
                )
                ev_name2, data2 = await _read_next_sse_event(admin_resp)
                assert ev_name2 == "event"
                assert data2["event_type"] == "demo.ping"
                assert data2["event"]["data"]["secret_metric"] == 42

                bridge.notify_stream_refresh(["status", "routes"], reason="test")
                ev_name3, data3 = await _read_next_sse_event(admin_resp)
                assert ev_name3 == "refresh"
                assert data3["reason"] == "test"

            # 3) Member receives connected + REDACTED refresh (never raw event payload!)
            async with client.get(
                "/api/v1/stream", cookies={SESSION_COOKIE: member_tok}
            ) as member_resp:
                assert member_resp.status == 200
                ev_name, data = await _read_next_sse_event(member_resp)
                assert ev_name == "connected"
                assert data["role"] == "member"
                assert data["can_view_events"] is False

                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.sensitive",
                        source_id="test_src",
                        data={"private": "must-not-leak"},
                    )
                )
                ev_name2, data2 = await _read_next_sse_event(member_resp)
                assert ev_name2 == "refresh"
                assert data2["reason"] == "event"
                assert "private" not in json.dumps(data2)
                assert "event" not in data2
    finally:
        await bridge.shutdown()
        assert bridge.stream_hub.subscriber_count == 0
