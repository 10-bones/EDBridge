"""Tests for StreamHub and authenticated GET /api/v1/stream SSE live updates."""

from __future__ import annotations

import asyncio
import contextlib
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
    hub = StreamHub(max_clients=3, max_clients_per_user=2, queue_maxsize=2)
    s1 = hub.subscribe("c1", user_id="u1", session_key="s1")
    s2 = hub.subscribe("c2", user_id="u1", session_key="s2")
    assert hub.subscriber_count == 2

    # Per-user cap prevents one user from starving other users
    with pytest.raises(RuntimeError, match="for user"):
        hub.subscribe("c3", user_id="u1", session_key="s3")

    # Different user can still subscribe until global cap is reached
    s3 = hub.subscribe("c3", user_id="u2", session_key="s3")
    with pytest.raises(RuntimeError, match="Maximum concurrent SSE"):
        hub.subscribe("c4", user_id="u3", session_key="s4")

    # Overflow queue (maxsize=2) -> oldest ("1") dropped, newest ("2", "3") retained
    hub.publish("refresh", {"n": 1})
    hub.publish("refresh", {"n": 2})
    hub.publish("refresh", {"n": 3})

    m1 = s1.queue.get_nowait()
    m2 = s1.queue.get_nowait()
    assert m1 is not None and m1["data"]["n"] == 2
    assert m2 is not None and m2["data"]["n"] == 3

    # Targeted session and user close helpers
    assert hub.close_session("s1") == 1
    assert s1.queue.get_nowait() is None
    assert hub.close_user("u1") == 1
    drained = [s2.queue.get_nowait() for _ in range(s2.queue.qsize())]
    assert drained[-1] is None
    assert hub.subscriber_count == 1

    hub.close_all()
    assert hub.subscriber_count == 0
    drained3 = [s3.queue.get_nowait() for _ in range(s3.queue.qsize())]
    assert drained3[-1] is None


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

                # Campaign-specific refresh reasons are redacted for non-admins
                bridge.notify_stream_refresh(["routes"], reason="route:secret_campaign_route")
                ev_name3, data3 = await _read_next_sse_event(member_resp)
                assert ev_name3 == "refresh"
                assert data3["reason"] == "route"
                assert "secret_campaign_route" not in json.dumps(data3)
    finally:
        await bridge.shutdown()
        assert bridge.stream_hub.subscriber_count == 0


@pytest.mark.asyncio
async def test_sse_stream_revocation_operator_campaign_scoping_and_prepare_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiohttp import web

    from edbridge.core.config import CampaignConfig, TargetEntryConfig

    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "state.db"), require_signed_bus=False),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
        targets={
            "t_allowed": TargetEntryConfig(plugin="generic.webhook"),
            "t_allowed ": TargetEntryConfig(plugin="generic.webhook"),
            "": TargetEntryConfig(plugin="generic.webhook"),
            "t_secret": TargetEntryConfig(plugin="generic.webhook"),
        },
        campaigns={
            "camp_a": CampaignConfig(name="Alpha", targets=["t_allowed", ""]),
            "camp_b": CampaignConfig(name="Secret", targets=["t_secret", "t_allowed "]),
        },
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=False,
    )
    bridge.stream_hub.keepalive_seconds = 0.1
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        admin = await bridge.auth.create_user("admin", "StrongPass123!", role=Role.ADMIN)
        op = await bridge.auth.create_user("op1", "StrongPass123!", role=Role.OPERATOR)
        await bridge.auth.set_campaign_membership(
            op.user_id,
            "camp_a",
            permissions=["campaign.view", "route.manage"],
            allowed_targets=["t_allowed", ""],
        )
        admin_tok = await bridge.auth.create_session(admin.user_id)
        op_tok = await bridge.auth.create_session(op.user_id)

        web_app = create_web_app(bridge)
        async with TestClient(TestServer(web_app)) as client:
            # 1) Non-admin operator sees raw events ONLY for exact nonempty allowed target
            async with client.get(
                "/api/v1/stream", cookies={SESSION_COOKIE: op_tok}
            ) as op_resp:
                ev0, d0 = await _read_next_sse_event(op_resp)
                assert ev0 == "connected" and d0["can_view_events"] is True

                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.secret",
                        source_id="src",
                        target_id="t_secret",
                        data={"classified": "nope"},
                    )
                )
                ev1, d1 = await _read_next_sse_event(op_resp)
                assert ev1 == "refresh"
                assert "classified" not in json.dumps(d1)

                # Trailing-whitespace distinct target ID and missing target_id must be redacted
                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.space_target",
                        source_id="src",
                        target_id="t_allowed ",
                        data={"spaced": "nope"},
                    )
                )
                ev1b, d1b = await _read_next_sse_event(op_resp)
                assert ev1b == "refresh"
                assert "spaced" not in json.dumps(d1b)

                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.no_target",
                        source_id="src",
                        target_id=None,
                        data={"empty_target": "nope"},
                    )
                )
                ev1c, d1c = await _read_next_sse_event(op_resp)
                assert ev1c == "refresh"
                assert "empty_target" not in json.dumps(d1c)

                await bridge.bus.publish(
                    InternalEvent(
                        event_type="demo.allowed",
                        source_id="src",
                        target_id="t_allowed",
                        data={"visible": "yes"},
                    )
                )
                ev2, d2 = await _read_next_sse_event(op_resp)
                assert ev2 == "event"
                assert d2["event"]["data"]["visible"] == "yes"

                # /api/v1/samples applies the exact same nonempty target filtering as SSE
                sm_res = await client.get(
                    "/api/v1/samples", cookies={SESSION_COOKIE: op_tok}
                )
                assert sm_res.status == 200
                sm_data = await sm_res.json()
                assert "demo.allowed" in sm_data["samples"]
                assert "demo.secret" not in sm_data["samples"]
                assert "demo.space_target" not in sm_data["samples"]
                assert "demo.no_target" not in sm_data["samples"]

                # 2) Revoking session via logout terminates open SSE stream immediately
                logout_res = await client.post(
                    "/api/v1/auth/logout", cookies={SESSION_COOKIE: op_tok}
                )
                assert logout_res.status == 200
                with pytest.raises(EOFError):
                    await _read_next_sse_event(op_resp, timeout=1.5)

            # 3) Direct DB session revocation (without logout) is caught by periodic revalidation
            op_tok2 = await bridge.auth.create_session(op.user_id)
            async with client.get(
                "/api/v1/stream", cookies={SESSION_COOKIE: op_tok2}
            ) as op_resp2:
                ev0, _ = await _read_next_sse_event(op_resp2)
                assert ev0 == "connected"
                await bridge.auth.revoke_session(op_tok2)
                with pytest.raises(EOFError):
                    await _read_next_sse_event(op_resp2, timeout=1.5)

            # 4) Failed resp.prepare() releases subscriber slot cleanly (no leak)
            before_count = bridge.stream_hub.subscriber_count
            orig_prepare = web.StreamResponse.prepare

            async def _boom_prepare(self_resp: Any, req: Any) -> Any:
                raise ConnectionResetError("client aborted during header prepare")

            monkeypatch.setattr(web.StreamResponse, "prepare", _boom_prepare)
            with contextlib.suppress(Exception):
                await client.get("/api/v1/stream", cookies={SESSION_COOKIE: admin_tok})
            monkeypatch.setattr(web.StreamResponse, "prepare", orig_prepare)
            assert bridge.stream_hub.subscriber_count == before_count
    finally:
        await bridge.shutdown()
        assert bridge.stream_hub.subscriber_count == 0
