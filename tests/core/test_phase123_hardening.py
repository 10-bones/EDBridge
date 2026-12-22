"""Regression tests for Phases 1–3 critical security, runtime, and outbox hardening."""

from __future__ import annotations

import asyncio
import socket
import textwrap
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner
from pydantic import ValidationError

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignMembership,
    CampaignPermission,
    Role,
    User,
    can_access_destination_with_permission,
    can_access_target_with_permission,
)
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    DestinationEntryConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
    PluginEntryConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.config_manager import MASK_SENTINEL, ConfigManager, mask_secrets
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage, TriggerMode
from edbridge.core.interfaces import BridgePlugin, EventSink
from edbridge.core.manifest import PluginManifest, PluginProvides
from edbridge.core.net import NetworkPolicyError, validate_outbound_url
from edbridge.core.permissions import PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.remote_rpc import RemoteRpcPluginProxy
from edbridge.core.rpc_host import SubprocessPluginProxy
from edbridge.core.security import (
    SignalSecurityError,
    encode_standard_webhook_secret,
    hash_plugin_code,
)
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.sdk.remote_server import create_remote_plugin_app
from edbridge.sdk.testing import load_plugin_from_spec


class _EventRecorderSink(EventSink):
    """Test sink that inspects `events` and can simulate transient failures / slow delivery."""

    def __init__(self, *, fail_times: int = 0, delay: float = 0.0) -> None:
        self.fail_times = fail_times
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        self.calls.append(
            {
                "destination_id": destination_id,
                "title": message.title,
                "events": list(events or []),
            }
        )
        if self.fail_times > 0:
            self.fail_times -= 1
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Upstream error https://hooks.example.test/webhooks/123/SUPERSECRET?token=abc",
            )
        return DeliveryReceipt(destination_id=destination_id, success=True)


class _EventRecorderPlugin(BridgePlugin):
    plugin_id = "rec_test"
    version = "1.0.0"

    def __init__(self, sink: _EventRecorderSink) -> None:
        self._sink = sink
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id,
            name="Recorder Test",
            version=self.version,
            provides=PluginProvides(sinks=["rec_test.sink"]),
        )

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_sink("rec_test.sink", self._sink)


class _UnhealthyRemotePlugin(BridgePlugin):
    plugin_id = "unhealthy_remote"
    version = "1.0.0"

    def __init__(self) -> None:
        self.healthy = False
        self.manifest = PluginManifest(
            plugin_id=self.plugin_id,
            name="Unhealthy Remote",
            version=self.version,
        )

    async def initialize(self, ctx: PluginContext) -> None:
        pass

    def register(self, registry: PluginRegistry) -> None:
        pass

    async def health_check(self) -> dict[str, Any]:
        return {"ok": self.healthy, "detail": "healthy" if self.healthy else "degraded"}


@pytest.mark.asyncio
async def test_remote_rpc_rejects_unsigned_response_and_blocks_http_shutdown() -> None:
    secret = encode_standard_webhook_secret("22" * 32)
    plugin = _UnhealthyRemotePlugin()

    # 1. Remote server blocks plugin.shutdown over HTTP & wires GET /health to health_check()
    remote_app = create_remote_plugin_app(plugin, webhook_secret=secret)
    async with TestClient(TestServer(remote_app)) as client:
        h1 = await client.get("/health")
        assert h1.status == 503
        plugin.healthy = True
        h2 = await client.get("/health")
        assert h2.status == 200

    # Proxy probing & calling plugin.shutdown over HTTP must fail (403)
    async with TestServer(remote_app) as server:
        endpoint = str(server.make_url("/rpc"))
        policy = OutboundNetworkPolicy(allow_private_networks=True, block_link_local=False)
        proxy = await RemoteRpcPluginProxy.probe_and_create(
            endpoint, webhook_secret=secret, network_policy=policy
        )
        try:
            with pytest.raises(RuntimeError, match="HTTP 403"):
                await proxy.rpc_call("plugin.shutdown", {})
        finally:
            await proxy.stop()

    # 2. Rogue remote server omitting Standard Webhooks response headers is rejected (fail-closed)
    async def rogue_rpc(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": plugin.get_manifest().model_dump(mode="json"),
            }
        )

    rogue_app = web.Application()
    rogue_app.router.add_post("/rpc", rogue_rpc)
    async with TestServer(rogue_app) as server:
        endpoint = str(server.make_url("/rpc"))
        policy = OutboundNetworkPolicy(allow_private_networks=True, block_link_local=False)
        with pytest.raises(SignalSecurityError, match="Missing Standard Webhooks"):
            await RemoteRpcPluginProxy.probe_and_create(
                endpoint, webhook_secret=secret, network_policy=policy
            )


def test_mask_secrets_covers_webhook_secret_and_env_defaults(tmp_path: Path) -> None:
    raw = {
        "plugins": {
            "remote_p": {
                "isolation": "remote",
                "endpoint": "https://example.test/rpc",
                "webhook_secret": "whsec_supersecretvalue",
                "signing_secret": "${MISSING_ENV:-fallback_secret}",
                "api_key": "${SAFE_ENV_REF}",
                "private_key": "-----BEGIN PRIVATE KEY-----",
            }
        }
    }
    masked = mask_secrets(raw)
    rp = masked["plugins"]["remote_p"]
    assert rp["webhook_secret"] == MASK_SENTINEL
    assert rp["signing_secret"] == MASK_SENTINEL
    assert rp["api_key"] == "${SAFE_ENV_REF}"
    assert rp["private_key"] == MASK_SENTINEL

    # Unmatched MASK_SENTINEL is never persisted literally
    cfg_path = tmp_path / "config.yaml"
    mgr = ConfigManager(cfg_path)
    mgr.save_raw({"plugins": {"p1": {"enabled": True, "settings": {}}}})
    mgr.save_raw({"plugins": {"p1": {"enabled": True, "webhook_secret": MASK_SENTINEL}}})
    loaded = mgr.read_raw()
    assert loaded["plugins"]["p1"]["webhook_secret"] == ""


@pytest.mark.asyncio
async def test_put_plugin_config_preserves_isolation_and_registry_rolls_back_collision(
    tmp_path: Path,
) -> None:
    # 1. PUT /api/v1/config/plugins/{id} merges onto existing YAML entry
    cfg_path = tmp_path / "config.yaml"
    mgr = ConfigManager(cfg_path)
    mgr.save_raw(
        {
            "app": {"database_path": ":memory:"},
            "plugins": {
                "my_remote": {
                    "enabled": True,
                    "isolation": "remote",
                    "endpoint": "https://remote.example.test/rpc",
                    "webhook_secret": "whsec_c2VjcmV0",
                    "settings": {"foo": "bar"},
                }
            },
        }
    )
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        plugins={
            "my_remote": PluginEntryConfig(
                enabled=False,
                isolation="remote",
                endpoint="https://remote.example.test/rpc",
                webhook_secret="whsec_c2VjcmV0",
                settings={"foo": "bar"},
            )
        },
    )
    app = BridgeApp(cfg, plugins=[], config_path=cfg_path)
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            r = await client.put(
                "/api/v1/config/plugins/my_remote",
                json={"enabled": False, "settings": {"foo": "baz"}},
            )
            assert r.status == 200
            saved = mgr.read_raw()["plugins"]["my_remote"]
            assert saved["isolation"] == "remote"
            assert saved["endpoint"] == "https://remote.example.test/rpc"
            assert saved["webhook_secret"] == "whsec_c2VjcmV0"
            assert saved["settings"]["foo"] == "baz"
    finally:
        await app.shutdown()

    # 2. PluginRegistry rolls back partial registrations on collision
    reg = PluginRegistry()
    orig_sink = _EventRecorderSink()
    p1 = _EventRecorderPlugin(orig_sink)
    rep1 = reg.register_plugin_with_alignment(p1, granted_permissions=set(), settings={})
    assert rep1.ok is True

    class _CollidingPlugin(BridgePlugin):
        plugin_id = "collider"
        version = "1.0.0"

        def __init__(self) -> None:
            self.manifest = PluginManifest(
                plugin_id="collider",
                name="Collider",
                version="1.0.0",
                provides=PluginProvides(sinks=["collider.fresh", "rec_test.sink"]),
            )

        async def initialize(self, ctx: PluginContext) -> None:
            pass

        def register(self, registry: PluginRegistry) -> None:
            registry.register_sink("collider.fresh", _EventRecorderSink())
            registry.register_sink("rec_test.sink", _EventRecorderSink())  # collides!

    rep2 = reg.register_plugin_with_alignment(
        _CollidingPlugin(), granted_permissions=set(), settings={}
    )
    assert rep2.ok is False
    assert "collider" not in reg.plugins
    assert "collider.fresh" not in reg.sinks
    assert reg.sinks["rec_test.sink"] is orig_sink


@pytest.mark.asyncio
async def test_strict_mode_blocks_unsigned_declarative_subprocess_spec_and_command(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    res = runner.invoke(
        cli, ["new-plugin", "sub_strict", "--kind", "source", "--out", str(tmp_path)]
    )
    assert res.exit_code == 0, res.output
    plugin_file = tmp_path / "sub_strict" / "plugin.py"

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", plugin_trust_mode="strict"),
        plugins={
            "sub_strict": PluginEntryConfig(
                enabled=True, isolation="subprocess", spec=str(plugin_file)
            ),
            "raw_cmd": PluginEntryConfig(
                enabled=True, isolation="subprocess", command=["python", "-c", "print('pwned')"]
            ),
        },
    )
    app = BridgeApp(cfg, plugins=[])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        assert "sub_strict" not in app.registry.plugins
        assert "raw_cmd" not in app.registry.plugins
        assert app.registry.alignments["sub_strict"].ok is False
        assert app.registry.alignments["raw_cmd"].ok is False
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_csrf_rejects_null_origin_and_cross_site_and_tls_cidr_anti_spoof() -> None:
    # Invalid CIDR raises ValidationError
    with pytest.raises(ValidationError):
        HttpInterfaceConfig(trusted_proxies=["not-a-cidr"])

    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                require_tls_for_remote_ingest=True,
                trusted_proxies=["127.0.0.0/8"],
            )
        ),
        targets={
            "ce_t": TargetEntryConfig(
                plugin="core.cloudevents", settings={"ingest_token": "tok-xyz"}
            )
        },
    )
    app = BridgeApp(cfg, plugins=[])
    await app.startup(start_sources=True, start_interfaces=False)
    web_app = create_web_app(app, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            # Origin: null rejected with 403
            r_null = await client.post(
                "/api/v1/tokens/generate", headers={"Origin": "null"}
            )
            assert r_null.status == 403

            # Sec-Fetch-Site: cross-site rejected with 403
            r_xsite = await client.post(
                "/api/v1/tokens/generate", headers={"Sec-Fetch-Site": "cross-site"}
            )
            assert r_xsite.status == 403

            # Spoofed X-Forwarded-For: 127.0.0.1 through trusted proxy WITHOUT HTTPS -> 403!
            r_spoof = await client.post(
                "/api/v1/ingest/handshake",
                json={"source": "core.cloudevents"},
                headers={
                    "Authorization": "Bearer tok-xyz",
                    "X-Forwarded-For": "127.0.0.1",
                },
            )
            assert r_spoof.status == 403

            # With X-Forwarded-Proto: https -> 200
            r_https = await client.post(
                "/api/v1/ingest/handshake",
                json={"source": "core.cloudevents"},
                headers={
                    "Authorization": "Bearer tok-xyz",
                    "X-Forwarded-For": "203.0.113.5",
                    "X-Forwarded-Proto": "https",
                },
            )
            assert r_https.status == 200
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_outbox_atomic_claim_rehydrates_events_and_prevents_dismiss_resurrection() -> None:
    sink = _EventRecorderSink(fail_times=1, delay=0.05)
    plugin = _EventRecorderPlugin(sink)
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=":memory:",
            delivery_retry_enabled=True,
            delivery_retry_max_attempts=3,
            delivery_retry_backoff_seconds=[1, 2],
        ),
        destinations={
            "rec_dest": DestinationEntryConfig(plugin="rec_test.sink"),
            "missing_dest": DestinationEntryConfig(plugin="nonexistent.sink"),
        },
        templates={"t1": {"name": "T1", "title": "Title {{ data.n }}", "body": "Body"}},
        routes={
            "r1": RouteEntryConfig(
                mode="manual", formatter="t1", destinations=["rec_dest", "missing_dest"]
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        ev = InternalEvent(event_type="custom.ev", source_id="src", data={"n": 42})
        res = await app.pipeline.execute(
            "r1", cfg.routes["r1"], [ev], trigger_mode=TriggerMode.MANUAL
        )
        # Missing sink produces a failed receipt (not silently dropped!)
        assert res.status == "error"
        assert len(res.receipts) == 2

        items = await app.list_delivery_outbox(statuses=["pending"])
        rec_item = next(i for i in items if i["destination_id"] == "rec_dest")
        missing_item = next(i for i in items if i["destination_id"] == "missing_dest")

        # Stored error must have redacted webhook token & query string
        assert "SUPERSECRET" not in (rec_item["last_error"] or "")
        assert "token=abc" not in (rec_item["last_error"] or "")
        assert len(rec_item["events"]) == 1
        assert rec_item["events"][0]["data"]["n"] == 42

        # Concurrent manual retry only delivers ONCE due to atomic 'processing' claim
        r1, r2 = await asyncio.gather(
            app.retry_delivery_now(rec_item["delivery_id"]),
            app.retry_delivery_now(rec_item["delivery_id"]),
        )
        assert (r1["ok"] and r1["receipt"] is not None) ^ (r2["ok"] and r2["receipt"] is not None)
        assert len(sink.calls) == 2  # 1 initial fail + 1 successful retry
        assert len(sink.calls[1]["events"]) == 1
        assert sink.calls[1]["events"][0].data["n"] == 42

        # In-flight 'processing' deliveries cannot be dismissed out from under their active sender;
        # once finalized, dismissing prevents any late retry_failed update from resurrecting it.
        claimed_item, _ = await app.state.claim_delivery_for_retry(missing_item["delivery_id"])
        assert claimed_item is not None
        assert await app.dismiss_delivery(missing_item["delivery_id"]) is False
        assert (
            await app.state.mark_delivery_retry_failed(
                missing_item["delivery_id"],
                error="attempt error",
                attempts=2,
                next_retry_at=None,
                dead_letter=True,
                lease_owner=claimed_item["lease_owner"],
                lease_generation=claimed_item["lease_generation"],
            )
            is True
        )
        assert await app.dismiss_delivery(missing_item["delivery_id"]) is True
        updated = await app.state.mark_delivery_retry_failed(
            missing_item["delivery_id"],
            error="late error",
            attempts=3,
            next_retry_at=None,
            dead_letter=True,
        )
        assert updated is False
        final_row = await app.state.get_delivery_outbox_item(missing_item["delivery_id"])
        assert final_row is not None and final_row["status"] == "dismissed"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_ssrf_ipv6_nat64_link_local_and_dns_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    strict = OutboundNetworkPolicy(
        allow_private_networks=False, block_link_local=True, allowed_hosts=["*"]
    )
    # Wildcard allowed_hosts must NOT override block_link_local
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[2002:a9fe:a9fe::1]/",
    ):
        with pytest.raises(NetworkPolicyError):
            await validate_outbound_url(bad, strict)

    # DNS failure fails closed
    def _fail_dns(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror("NXDOMAIN")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_dns)
    with pytest.raises(NetworkPolicyError, match="failed DNS resolution"):
        await validate_outbound_url("https://nonexistent.invalid/hook", strict)


@pytest.mark.asyncio
async def test_cross_campaign_rbac_coupled_permissions_and_timer_scoping() -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        campaigns={
            "camp_a": CampaignConfig(
                name="A", targets=["t_a"], destinations=["d_a"], routes=["r_a"]
            ),
            "camp_b": CampaignConfig(
                name="B", targets=["t_b"], destinations=["d_b"], routes=["r_b"]
            ),
        },
        targets={
            "t_a": TargetEntryConfig(plugin="p.poller"),
            "t_b": TargetEntryConfig(plugin="p.poller"),
        },
        destinations={
            "d_a": DestinationEntryConfig(plugin="p.sink"),
            "d_b": DestinationEntryConfig(plugin="p.sink"),
        },
    )
    user = User(
        user_id="u1",
        username="cmdr",
        role=Role.COMMANDER,
        memberships={
            "camp_a": CampaignMembership(
                campaign_id="camp_a",
                permissions={
                    CampaignPermission.CARD_SEND.value,
                    CampaignPermission.DATA_POLL.value,
                },
            ),
            "camp_b": CampaignMembership(
                campaign_id="camp_b",
                permissions={CampaignPermission.CAMPAIGN_VIEW.value},
            ),
        },
    )
    assert can_access_destination_with_permission(user, "d_a", cfg, CampaignPermission.CARD_SEND)
    assert not can_access_destination_with_permission(
        user, "d_b", cfg, CampaignPermission.CARD_SEND
    )
    assert can_access_target_with_permission(user, "t_a", cfg, CampaignPermission.DATA_POLL)
    assert not can_access_target_with_permission(user, "t_b", cfg, CampaignPermission.DATA_POLL)


@pytest.mark.asyncio
async def test_editor_asset_csp_sandbox_and_code_digest_includes_assets(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "ed_plug"
    assets_dir = plugin_dir / "studio_assets"
    assets_dir.mkdir(parents=True)
    asset_file = assets_dir / "editor.html"
    asset_file.write_text("<!doctype html><html><body>v1</body></html>", encoding="utf-8")
    plugin_file = plugin_dir / "plugin.py"
    plugin_file.write_text(
        textwrap.dedent(
            """
            from edbridge.core.interfaces import BridgePlugin
            from edbridge.core.manifest import PluginManifest, PluginStudioConfig, StudioEditorSpec
            from edbridge.core.permissions import PluginContext
            from edbridge.core.registry import PluginRegistry

            class EdPlugin(BridgePlugin):
                plugin_id = "ed_plug_test"
                version = "1.0.0"
                manifest = PluginManifest(
                    plugin_id="ed_plug_test",
                    name="Ed Plug",
                    version="1.0.0",
                    studio=PluginStudioConfig(
                        editors=[
                            StudioEditorSpec(
                                editor_id="ed_plug_test.custom",
                                label="Custom",
                                entry_asset="editor.html",
                            )
                        ]
                    ),
                )
                async def initialize(self, ctx: PluginContext) -> None:
                    pass
                def register(self, registry: PluginRegistry) -> None:
                    pass
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    cls = load_plugin_from_spec(str(plugin_file))
    digest_v1 = hash_plugin_code(cls)
    asset_file.write_text("<!doctype html><html><body>v2-tampered</body></html>", encoding="utf-8")
    digest_v2 = hash_plugin_code(cls)
    assert digest_v1 != digest_v2

    cfg = BridgeConfig(app=AppSettings(database_path=":memory:"))
    app = BridgeApp(cfg, plugins=[cls()])
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            r = await client.get("/api/v1/plugins/ed_plug_test/editor-assets/editor.html")
            assert r.status == 200
            csp = r.headers.get("Content-Security-Policy", "")
            assert "sandbox allow-scripts;" in csp
            assert "frame-ancestors 'self';" in csp
            assert r.headers.get("X-Frame-Options") == "SAMEORIGIN"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_subprocess_ingestor_forwards_events_to_host_bus(tmp_path: Path) -> None:
    plugin_file = tmp_path / "sub_ingest.py"
    plugin_file.write_text(
        textwrap.dedent(
            """
            from typing import Any
            from edbridge.core.events import InternalEvent
            from edbridge.core.interfaces import BridgePlugin, EventIngestor
            from edbridge.core.manifest import PluginManifest, PluginProvides
            from edbridge.core.permissions import Permission, PluginContext
            from edbridge.core.registry import PluginRegistry
            from edbridge.core.targets import Target

            class _Ing(EventIngestor):
                def __init__(self, ctx: PluginContext) -> None:
                    self._ctx = ctx
                async def ingest(
                    self, payload: dict[str, Any], *, target: Target
                ) -> dict[str, Any]:
                    ev = InternalEvent(
                        event_type="sub.ingested",
                        source_id="sub_ingest",
                        target_id=target.target_id,
                        data={"val": payload.get("val", 0)},
                    )
                    await self._ctx.bus.publish(ev)
                    return {"ok": True, "accepted": 1}

            class SubIngestPlugin(BridgePlugin):
                plugin_id = "sub_ingest"
                version = "1.0.0"
                default_permissions = (Permission.EVENT_PUBLISH,)
                manifest = PluginManifest(
                    plugin_id="sub_ingest",
                    name="Sub Ingest",
                    version="1.0.0",
                    required_permissions=[Permission.EVENT_PUBLISH],
                    provides=PluginProvides(ingestors=["sub_ingest.feed"]),
                )
                async def initialize(self, ctx: PluginContext) -> None:
                    self._ctx = ctx
                def register(self, registry: PluginRegistry) -> None:
                    registry.register_ingestor("sub_ingest.feed", _Ing(self._ctx))
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )

    proxy = await SubprocessPluginProxy.from_python_spec(str(plugin_file), timeout=15.0)
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", require_signed_bus=True),
        targets={
            "t_ing": TargetEntryConfig(
                plugin="sub_ingest.feed", settings={"ingest_token": "sub-tok"}
            )
        },
    )
    app = BridgeApp(cfg, plugins=[proxy])
    received: list[InternalEvent] = []
    await app.startup(start_sources=True, start_interfaces=False)
    try:

        async def _on_ev(ev: InternalEvent) -> None:
            received.append(ev)

        app.bus.subscribe("sub.*", _on_ev, owner_id="test")
        res = await app.ingest_events("sub_ingest.feed", "sub-tok", {"val": 777})
        assert res["ok"] is True
        await app.bus.drain()
        assert len(received) == 1
        assert received[0].data["val"] == 777
    finally:
        await app.shutdown()


def test_cli_serve_plugin_rejects_invalid_secret() -> None:
    runner = CliRunner()
    r = runner.invoke(
        cli,
        ["serve-plugin", "nonexistent:Plugin", "--secret", "whsec_***invalid-base64***"],
    )
    assert r.exit_code != 0
    assert "Invalid --secret" in r.output
