"""Phase 1 Squad Readiness regression tests: delivery retry queue, dead-letter & security APIs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
    load_config,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import BridgePlugin, EventSink, MessageFormatter, TargetPoller
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.security import generate_publisher_keypair
from edbridge.core.targets import Target
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE


class _StaticPoller(TargetPoller):
    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        return [
            InternalEvent(
                source_id="flaky_test",
                target_id=target.target_id,
                event_type="flaky.ping",
                data={"msg": "hello squad"},
            )
        ]


class _SimpleFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [OutboundMessage(title="Alert", description=str(event.data.get("msg", "")))]


class _FlakySink(EventSink):
    def __init__(self, fail_times: int = 2) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.delivered_bodies: list[str] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        self.calls += 1
        if self.calls <= self.fail_times:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Simulated HTTP 503 (attempt {self.calls})",
            )
        self.delivered_bodies.append(message.description)
        return DeliveryReceipt(
            destination_id=destination_id,
            success=True,
            external_message_id=f"msg-{self.calls}",
        )


class _FlakyPlugin(BridgePlugin):
    plugin_id = "flaky_test"

    def __init__(self, sink: _FlakySink) -> None:
        self._sink = sink

    def get_manifest(self) -> PluginManifest:
        return PluginManifest(
            plugin_id=self.plugin_id,
            name="Flaky Test Plugin",
            provides=PluginProvides(
                pollers=["flaky_test.src"],
                formatters=["flaky_fmt"],
                sinks=["flaky_test.sink"],
            ),
        )

    async def initialize(self, ctx: PluginContext) -> None:
        return None

    def register(self, registry: PluginRegistry) -> None:
        registry.register_poller("flaky_test.src", _StaticPoller())
        registry.register_formatter("flaky_fmt", _SimpleFormatter())
        registry.register_sink("flaky_test.sink", self._sink)


def _make_flaky_config(max_attempts: int = 4) -> BridgeConfig:
    return BridgeConfig(
        app=AppSettings(
            database_path=":memory:",
            delivery_retry_enabled=True,
            delivery_retry_max_attempts=max_attempts,
            delivery_retry_backoff_seconds=[1, 2, 5],
        ),
        targets={"src1": TargetEntryConfig(plugin="flaky_test.src")},
        destinations={"dest1": DestinationEntryConfig(plugin="flaky_test.sink")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                poll_targets=["src1"],
                formatter="flaky_fmt",
                destinations=["dest1"],
            )
        },
    )


async def _force_all_pending_due(app: BridgeApp) -> None:
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    conn = app.state._require_conn()
    await conn.execute(
        "UPDATE delivery_outbox SET next_retry_at = ? WHERE status = 'pending'",
        (past,),
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_delivery_retry_queue_backoff_and_recovery() -> None:
    sink = _FlakySink(fail_times=2)
    app = BridgeApp(_make_flaky_config(max_attempts=4), plugins=[_FlakyPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Attempt 1 fails during pipeline execution and enqueues into SQLite outbox
        res = await app.trigger_route("r1", force=True)
        assert res.status == "error"
        items = await app.list_delivery_outbox(statuses=["pending", "dead_letter"])
        assert len(items) == 1
        assert items[0]["status"] == "pending"
        assert items[0]["attempts"] == 1
        assert "HTTP 503" in (items[0]["last_error"] or "")

        # Attempt 2 via retry worker still fails -> stays pending, attempts increments to 2
        await _force_all_pending_due(app)
        s1 = await app.process_delivery_retries()
        assert s1["processed"] == 1
        assert s1["rescheduled"] == 1
        items = await app.list_delivery_outbox(statuses=["pending", "dead_letter"])
        assert len(items) == 1
        assert items[0]["status"] == "pending"
        assert items[0]["attempts"] == 2

        # Attempt 3 succeeds -> marked delivered, active outbox is empty
        await _force_all_pending_due(app)
        s2 = await app.process_delivery_retries()
        assert s2["delivered"] == 1
        assert sink.delivered_bodies == ["hello squad"]
        assert await app.list_delivery_outbox(statuses=["pending", "dead_letter"]) == []
        assert app.get_status()["pending_retries"] == 0
        assert app.get_status()["dead_letters"] == 0
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_delivery_dead_letter_manual_retry_and_dismiss_api() -> None:
    sink = _FlakySink(fail_times=2)
    app = BridgeApp(_make_flaky_config(max_attempts=2), plugins=[_FlakyPlugin(sink)])
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app, api_token="")
    server = TestServer(web_app)
    client = TestClient(server)
    await client.start_server()
    try:
        # Attempt 1 fails -> enqueued pending
        await app.trigger_route("r1", force=True)
        # Attempt 2 fails -> max_attempts=2 reached -> dead_letter
        await _force_all_pending_due(app)
        summary = await app.process_delivery_retries()
        assert summary["dead_lettered"] == 1

        st_resp = await client.get("/api/v1/status")
        assert st_resp.status == 200
        st_data = await st_resp.json()
        assert st_data["dead_letters"] == 1
        assert st_data["pending_retries"] == 0

        list_resp = await client.get("/api/v1/deliveries")
        assert list_resp.status == 200
        list_data = await list_resp.json()
        assert len(list_data["deliveries"]) == 1
        did = list_data["deliveries"][0]["delivery_id"]
        assert list_data["deliveries"][0]["status"] == "dead_letter"

        # Now sink is healthy (fail_times=2 already exhausted): manual retry succeeds!
        retry_resp = await client.post(f"/api/v1/deliveries/{did}/retry")
        assert retry_resp.status == 200
        retry_data = await retry_resp.json()
        assert retry_data["ok"] is True
        assert retry_data["item"]["status"] == "delivered"
        assert sink.delivered_bodies == ["hello squad"]

        # Trigger another failure and dismiss it via DELETE
        sink.fail_times = sink.calls + 5
        await app.trigger_route("r1", force=True)
        list_data2 = await (await client.get("/api/v1/deliveries")).json()
        assert len(list_data2["deliveries"]) == 1
        did2 = list_data2["deliveries"][0]["delivery_id"]

        del_resp = await client.delete(f"/api/v1/deliveries/{did2}")
        assert del_resp.status == 200
        assert (await del_resp.json())["ok"] is True

        list_data3 = await (await client.get("/api/v1/deliveries")).json()
        assert list_data3["deliveries"] == []
    finally:
        await client.close()
        await app.shutdown()


@pytest.mark.asyncio
async def test_security_network_and_trusted_keys_api(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "data" / "test.db"
    cfg_data = {
        "app": {
            "name": "sec-test",
            "database_path": str(db_path),
            "plugin_trust_mode": "warn",
            "require_signed_bus": True,
        },
        "interfaces": {
            "http": {
                "enabled": True,
                "auth_mode": "remote",
                "trusted_proxies": [],
            }
        },
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    cfg = load_config(cfg_path)
    app = BridgeApp(cfg, config_path=cfg_path)
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app, api_token="")
    server = TestServer(web_app)
    client = TestClient(server)
    await client.start_server()
    try:
        admin = await app.auth.create_user("admin", "StrongPass!123", role=Role.ADMIN)
        admin_tok = await app.auth.create_session(admin.user_id)
        cmdr = await app.auth.create_user("cmdr1", "StrongPass!123", role=Role.COMMANDER)
        cmdr_tok = await app.auth.create_session(cmdr.user_id)

        # Non-admin must be blocked from security & trusted-keys endpoints
        r_forbid = await client.get("/api/v1/security", cookies={SESSION_COOKIE: cmdr_tok})
        assert r_forbid.status == 403
        r_forbid2 = await client.put(
            "/api/v1/security",
            json={"plugin_trust_mode": "strict"},
            cookies={SESSION_COOKIE: cmdr_tok},
        )
        assert r_forbid2.status == 403

        # Admin reads security state (remote mode defaults private LAN blocked)
        r_get = await client.get("/api/v1/security", cookies={SESSION_COOKIE: admin_tok})
        assert r_get.status == 200
        sec = await r_get.json()
        assert sec["auth_mode"] == "remote"
        assert sec["effective_network"]["allow_private_networks"] is False

        # Admin updates SSRF policy, trusted_proxies, trust mode, and retry config
        r_put = await client.put(
            "/api/v1/security",
            json={
                "plugin_trust_mode": "strict",
                "require_signed_bus": True,
                "trusted_proxies": ["127.0.0.1", "10.0.0.0/8"],
                "require_tls_for_remote_ingest": True,
                "delivery_retry_enabled": True,
                "delivery_retry_max_attempts": 5,
                "delivery_retry_backoff_seconds": [15, 60, 300],
                "network": {
                    "allow_private_networks": False,
                    "block_link_local": True,
                    "require_https_for_remote": True,
                    "allowed_hosts": ["hooks.squad.local"],
                    "blocked_hosts": ["*.evil.example"],
                    "max_redirects": 3,
                },
            },
            cookies={SESSION_COOKIE: admin_tok},
        )
        assert r_put.status == 200
        assert app.config.app.plugin_trust_mode == "strict"
        assert app.config.app.delivery_retry_max_attempts == 5
        assert app.config.app.network.allowed_hosts == ["hooks.squad.local"]
        assert app.config.interfaces.http.trusted_proxies == ["127.0.0.1", "10.0.0.0/8"]

        # Pin invalid PEM -> 400
        r_bad = await client.post(
            "/api/v1/security/trusted-keys",
            json={"publisher": "BadPub", "public_key_pem": "NOT A PEM"},
            cookies={SESSION_COOKIE: admin_tok},
        )
        assert r_bad.status == 400

        # Pin valid Ed25519 publisher key -> 201
        _, pub_pem, expected_kid = generate_publisher_keypair()
        r_add = await client.post(
            "/api/v1/security/trusted-keys",
            json={"publisher": "SquadOps Official", "public_key_pem": pub_pem},
            cookies={SESSION_COOKIE: admin_tok},
        )
        assert r_add.status == 201
        added = await r_add.json()
        assert added["key_id"] == expected_kid

        sec_after = await (
            await client.get("/api/v1/security", cookies={SESSION_COOKIE: admin_tok})
        ).json()
        assert len(sec_after["trusted_publishers"]) == 1
        assert sec_after["trusted_publishers"][0]["key_id"] == expected_kid

        # Revoke pinned key -> 200, second revoke -> 404
        r_del = await client.delete(
            f"/api/v1/security/trusted-keys/{expected_kid}",
            cookies={SESSION_COOKIE: admin_tok},
        )
        assert r_del.status == 200
        r_del2 = await client.delete(
            f"/api/v1/security/trusted-keys/{expected_kid}",
            cookies={SESSION_COOKIE: admin_tok},
        )
        assert r_del2.status == 404
    finally:
        await client.close()
        await app.shutdown()
