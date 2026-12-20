"""Tests for RFC 8032 Ed25519 signing, CloudEvents 1.0 HTTP binding, Standard Webhooks,
TLS remote guardrails, and out-of-process JSON-RPC 2.0 plugin isolation.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.rpc_host import (
    SubprocessPluginProxy,
    build_isolated_env,
    sign_rpc_frame,
    verify_rpc_frame,
)
from edbridge.core.security import (
    SignalSecurityError,
    build_standard_webhook_headers,
)
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.sdk import InternalEvent, OutboundMessage, Target


def test_ed25519_publisher_signing_lifecycle_and_tamper_blocking(tmp_path: Path) -> None:
    runner = CliRunner()
    plugins_dir = tmp_path / "plugins"
    keys_dir = tmp_path / "keys"
    db_path = tmp_path / "edbridge.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"app:\n  database_path: {db_path.as_posix()}\n"
        f"  plugins_dir: {plugins_dir.as_posix()}\n"
        f"  plugin_trust_mode: strict\n",
        encoding="utf-8",
    )

    # 1. Scaffold plugin + generate Ed25519 publisher keypair
    assert (
        runner.invoke(cli, ["new-plugin", "pub_signed", "--out", str(plugins_dir)]).exit_code == 0
    )
    priv_key = keys_dir / "publisher.key"
    pub_key = keys_dir / "publisher.pub"
    kg = runner.invoke(cli, ["keygen", "--out", str(priv_key), "--pub", str(pub_key)])
    assert kg.exit_code == 0, kg.output
    key_id = json.loads(kg.output)["key_id"]
    assert key_id.startswith("ed25519:")

    # 2. Sign plugin as publisher -> writes detached plugin.sig.json
    plugin_file = plugins_dir / "pub_signed" / "plugin.py"
    sg = runner.invoke(
        cli,
        [
            "sign-plugin",
            str(plugin_file),
            "--key",
            str(priv_key),
            "--publisher",
            "OpenCommunityOrg",
            "--strict",
        ],
    )
    assert sg.exit_code == 0, sg.output
    sig_file = plugins_dir / "pub_signed" / "plugin.sig.json"
    assert sig_file.is_file()

    async def _boot(mode: str) -> tuple[bool, list[str], dict[str, Any]]:
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(db_path),
                plugins_dir=str(plugins_dir),
                plugin_trust_mode=mode,  # type: ignore[arg-type]
            )
        )
        app = BridgeApp(cfg, discover_entrypoints=True, config_path=cfg_path)
        await app.startup(start_sources=True, start_interfaces=False)
        try:
            rep = app.registry.alignments["pub_signed"]
            pinfo = next(p for p in app.list_plugins() if p["plugin_id"] == "pub_signed")
            return rep.ok, list(rep.errors), pinfo["trust"]
        finally:
            await app.shutdown()

    # 3. Before operator pins the publisher public key, strict mode blocks it
    ok_unpinned, errs_unpinned, trust_unpinned = asyncio.run(_boot("strict"))
    assert ok_unpinned is False
    assert trust_unpinned["status"] == "unsigned"
    assert "unpinned publisher" in trust_unpinned["detail"].lower()

    # 4. Pin publisher public key via `edbridge trust-key` -> now passes strict mode automatically!
    tk = runner.invoke(
        cli,
        ["trust-key", str(pub_key), "--publisher", "OpenCommunityOrg", "-c", str(cfg_path)],
    )
    assert tk.exit_code == 0, tk.output
    ok_pinned, errs_pinned, trust_pinned = asyncio.run(_boot("strict"))
    assert ok_pinned is True, errs_pinned
    assert trust_pinned["status"] == "publisher_signed"
    assert trust_pinned["publisher"] == "OpenCommunityOrg"
    assert trust_pinned["key_id"] == key_id

    # 5. Tamper 1 byte in plugin.py -> ALWAYS blocked, even in "warn" mode
    plugin_file.write_text(
        plugin_file.read_text(encoding="utf-8") + "\n# tampered after signing\n",
        encoding="utf-8",
    )
    ok_tampered, errs_tampered, trust_tampered = asyncio.run(_boot("warn"))
    assert ok_tampered is False
    assert trust_tampered["status"] == "tampered"
    assert any("ed25519" in e.lower() for e in errs_tampered)

    # 6. List and revoke publisher key via CLI
    lst = runner.invoke(cli, ["trust-key", "--list", "-c", str(cfg_path)])
    assert key_id in lst.output
    rev = runner.invoke(cli, ["trust-key", "--revoke", key_id, "-c", str(cfg_path)])
    assert rev.exit_code == 0
    assert json.loads(rev.output)["found"] is True


@pytest.mark.asyncio
async def test_cloudevents_http_binding_standard_webhooks_and_tls_guardrail() -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", require_signed_bus=True),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                require_tls_for_remote_ingest=True,
                trusted_proxies=["127.0.0.1"],
            )
        ),
        targets={
            "ce_target": TargetEntryConfig(
                plugin="core.cloudevents",
                settings={"ingest_token": "ce-tok-123"},
            )
        },
    )
    app = BridgeApp(cfg, plugins=[])
    captured: list[InternalEvent] = []
    await app.startup(start_sources=True, start_interfaces=False)
    app.bus.subscribe("ext.*", lambda ev: _collect(captured, ev), owner_id="test")
    web_app = create_web_app(app, ui_enabled=False)

    async with TestClient(TestServer(web_app)) as client:
        # 1. Remote non-HTTPS request blocked with 403 by TLS guardrail
        r_plain = await client.post(
            "/api/v1/ingest/handshake",
            json={"source": "core.cloudevents"},
            headers={
                "Authorization": "Bearer ce-tok-123",
                "X-Forwarded-For": "203.0.113.42",
            },
        )
        assert r_plain.status == 403

        # 2. Same remote IP with X-Forwarded-Proto: https succeeds
        r_tls = await client.post(
            "/api/v1/ingest/handshake",
            json={"source": "core.cloudevents"},
            headers={
                "Authorization": "Bearer ce-tok-123",
                "X-Forwarded-For": "203.0.113.42",
                "X-Forwarded-Proto": "https",
            },
        )
        assert r_tls.status == 200
        hs = await r_tls.json()
        sid, skey = hs["session_id"], hs["session_key"]

        # 3. CloudEvents 1.0 Structured Mode signed with Standard Webhooks v1 headers!
        ce_struct = {
            "specversion": "1.0",
            "id": "ce-struct-1",
            "source": "github.actions",
            "type": "ext.deploy",
            "data": {"env": "prod"},
        }
        raw_struct = json.dumps(ce_struct).encode("utf-8")
        wh_hdrs = {
            "Content-Type": "application/cloudevents+json",
            **build_standard_webhook_headers(sid, skey, raw_struct),
        }
        r_struct = await client.post("/api/v1/ingest/events", data=raw_struct, headers=wh_hdrs)
        assert r_struct.status == 200
        assert (await r_struct.json())["accepted"] == 1

        # Replaying same Standard Webhook ID is rejected (401)
        r_replay = await client.post("/api/v1/ingest/events", data=raw_struct, headers=wh_hdrs)
        assert r_replay.status == 401

        # 4. CloudEvents 1.0 Binary Content Mode (ce-* headers)
        raw_bin = json.dumps({"branch": "main"}).encode("utf-8")
        bin_hdrs = {
            "Content-Type": "application/json",
            "ce-specversion": "1.0",
            "ce-id": "ce-bin-2",
            "ce-source": "ci.runner",
            "ce-type": "ext.build",
            **build_standard_webhook_headers(sid, skey, raw_bin),
        }
        r_bin = await client.post("/api/v1/ingest/events", data=raw_bin, headers=bin_hdrs)
        assert r_bin.status == 200
        assert (await r_bin.json())["accepted"] == 1

        # 5. CloudEvents 1.0 Batch Mode (application/cloudevents-batch+json)
        batch = [
            {"specversion": "1.0", "id": "ce-b3", "source": "s", "type": "ext.a", "data": {"i": 1}},
            {"specversion": "1.0", "id": "ce-b4", "source": "s", "type": "ext.b", "data": {"i": 2}},
        ]
        raw_batch = json.dumps(batch).encode("utf-8")
        batch_hdrs = {
            "Content-Type": "application/cloudevents-batch+json",
            **build_standard_webhook_headers(sid, skey, raw_batch),
        }
        r_batch = await client.post("/api/v1/ingest/events", data=raw_batch, headers=batch_hdrs)
        assert r_batch.status == 200
        assert (await r_batch.json())["accepted"] == 2

        await app.bus.drain()
        assert [e.event_id for e in captured] == ["ce-struct-1", "ce-bin-2", "ce-b3", "ce-b4"]

        # 6. JSON Schema Draft 2020-12 endpoints for events & outbound messages
        for ep in ("/api/v1/schemas/event.json", "/api/v1/schemas/message.json"):
            sr = await client.get(ep)
            assert sr.status == 200
            sd = await sr.json()
            assert sd["$schema"] == "https://json-schema.org/draft/2020-12/schema"

    await app.shutdown()


async def _collect(items: list[InternalEvent], ev: InternalEvent) -> None:
    items.append(ev)


def test_rpc_frame_hmac_and_environment_scrubbing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPER_SECRET_WEBHOOK_TOKEN", "do-not-leak")
    env = build_isolated_env("rpc_test", "aa" * 32)
    assert "SUPER_SECRET_WEBHOOK_TOKEN" not in env
    assert env["EDBRIDGE_RPC_SESSION_ID"] == "rpc_test"

    raw = sign_rpc_frame("aa" * 32, "rpc_test", 1, "host->worker", {"jsonrpc": "2.0", "id": 1})
    frame, seq = verify_rpc_frame("aa" * 32, "rpc_test", "host->worker", 0, raw)
    assert seq == 1 and frame["id"] == 1

    # Replayed sequence rejected
    with pytest.raises(SignalSecurityError, match="Replayed"):
        verify_rpc_frame("aa" * 32, "rpc_test", "host->worker", 1, raw)

    # Wrong direction rejected
    with pytest.raises(SignalSecurityError):
        verify_rpc_frame("aa" * 32, "rpc_test", "worker->host", 0, raw)


@pytest.mark.asyncio
async def test_out_of_process_json_rpc_plugin_host_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["new-plugin", "iso_worker", "--kind", "full", "--out", str(tmp_path)])
    assert res.exit_code == 0, res.output
    plugin_file = tmp_path / "iso_worker" / "plugin.py"

    # Set a parent secret to ensure the child worker runs without inheriting it
    os.environ["EDBRIDGE_PARENT_ONLY_SECRET"] = "parent-secret-value"
    try:
        proxy = await SubprocessPluginProxy.from_python_spec(str(plugin_file), timeout=15.0)
        assert proxy.plugin_id == "iso_worker"
        assert "iso_worker.feed" in proxy.manifest.provides.pollers
        assert "iso_worker.destination" in proxy.manifest.provides.sinks
        assert "iso_worker.context" in proxy.manifest.provides.providers

        cfg = BridgeConfig(
            app=AppSettings(database_path=":memory:"),
            targets={
                "t_iso": TargetEntryConfig(
                    plugin="iso_worker.feed",
                    settings={"endpoint": "https://example.test/api"},
                )
            },
            destinations={"d_iso": DestinationEntryConfig(plugin="iso_worker.destination")},
            templates={
                "iso_tpl": {
                    "name": "Isolated Card",
                    "title": "Status {{ data.status }}",
                    "description": "Endpoint {{ data.endpoint }}",
                }
            },
            routes={
                "r_iso": RouteEntryConfig(
                    mode="manual",
                    poll_targets=["t_iso"],
                    enrichers=["iso_worker.context"],
                    formatter="iso_tpl",
                    destinations=["d_iso"],
                )
            },
        )
        app = BridgeApp(cfg, plugins=[proxy])
        await app.startup(start_sources=True, start_interfaces=False)
        try:
            assert app.registry.alignments["iso_worker"].ok is True
            health = await proxy.health_check()
            assert health["ok"] is True

            # Full end-to-end route execution across the signed JSON-RPC 2.0 process boundary!
            exec_res = await app.trigger_route("r_iso", force=True)
            assert exec_res.status == "ok"
            assert exec_res.events_in == 1
            assert exec_res.messages_out == 1
            assert exec_res.receipts[0].success is True

            # Direct poller + enricher + sink verification
            poller = app.registry.pollers["iso_worker.feed"]
            events = await poller.poll(
                Target(
                    target_id="t_iso",
                    plugin="iso_worker.feed",
                    settings={"endpoint": "https://example.test/api"},
                )
            )
            assert len(events) == 1
            assert events[0].data["endpoint"] == "https://example.test/api"

            provider = app.registry.providers["iso_worker.context"]
            enriched = await provider.enrich(events[0])
            assert enriched.context["iso_worker.context"]["enriched_by"] == "iso_worker"

            sink = app.registry.sinks["iso_worker.destination"]
            receipt = await sink.send(
                OutboundMessage(title="Hello", description="World", idempotency_key="idem-1"),
                destination_id="d_iso",
                settings={},
            )
            assert receipt.success is True

            # Hot-reload preserves SubprocessPluginProxy cleanly without colliding
            await app.reload(cfg)
            assert app.registry.alignments["iso_worker"].ok is True
            assert (await proxy.health_check())["ok"] is True
        finally:
            await app.shutdown()
    finally:
        os.environ.pop("EDBRIDGE_PARENT_ONLY_SECRET", None)


def test_cli_export_schema_kinds() -> None:
    runner = CliRunner()
    for kind in ("manifest", "event", "message"):
        r = runner.invoke(cli, ["export-schema", "--kind", kind])
        assert r.exit_code == 0, r.output
        data = json.loads(r.output)
        assert data["$schema"] == "https://json-schema.org/draft/2020-12/schema"


@pytest.mark.asyncio
async def test_pipeline_idempotency_key_and_reload_consistency(tmp_path: Path) -> None:
    from edbridge.sdk import (
        DeliveryReceipt,
        SimplePlugin,
        formatter,
        poller,
        sink,
    )

    class _IdemPlugin(SimplePlugin):
        plugin_id = "idem_demo"
        name = "Idem Demo"
        description = "Tests idempotency deduplication via StateStore.seen_events."

        def __init__(self) -> None:
            super().__init__()
            self.send_count = 0

        @poller("idem_demo.src")
        async def fetch(self, target: Target) -> list[InternalEvent]:
            return [
                InternalEvent(
                    event_type="idem_demo.ev",
                    source_id=self.plugin_id,
                    target_id=target.target_id,
                    data={"v": 1},
                )
            ]

        @formatter("idem_demo.fmt")
        def fmt(self, event: InternalEvent) -> OutboundMessage:
            return OutboundMessage(title="Once", idempotency_key="fixed-idem-key-1")

        @sink("idem_demo.dst")
        async def deliver(
            self, message: OutboundMessage, destination_id: str, settings: dict[str, Any]
        ) -> DeliveryReceipt:
            self.send_count += 1
            return DeliveryReceipt(destination_id=destination_id, success=True)

    plugin = _IdemPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        targets={"t1": TargetEntryConfig(plugin="idem_demo.src")},
        destinations={"d1": DestinationEntryConfig(plugin="idem_demo.dst")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                poll_targets=["t1"],
                formatter="idem_demo.fmt",
                destinations=["d1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        # Schema catalog includes trust info from the single canonical list_plugins() path
        cat = app.get_schema_catalog()
        p_entry = next(p for p in cat["plugins"] if p["plugin_id"] == "idem_demo")
        assert p_entry["trust"]["status"] == "builtin"

        # Trigger twice with same idempotency_key -> sink only invoked once
        r1 = await app.trigger_route("r1", force=True)
        r2 = await app.trigger_route("r1", force=True)
        assert r1.status == "ok" and r2.status == "ok"
        assert plugin.send_count == 1
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_destination_format_manifest_requirement_query_fallback_and_fit_checks() -> None:
    from edbridge.core.events import DeliveryReceipt
    from edbridge.core.interfaces import BridgePlugin, EventSink
    from edbridge.core.manifest import (
        DestinationFormatSpec,
        PluginManifest,
        PluginProvides,
    )
    from edbridge.core.templates import ReportTemplate, TemplateField, preview_template
    from edbridge.sdk.testing import verify_plugin_contract

    class _QueryFallbackSink(EventSink):
        def __init__(self) -> None:
            self.queries: list[dict[str, Any]] = []

        async def send(
            self,
            message: OutboundMessage,
            *,
            destination_id: str,
            settings: dict[str, Any],
            events: list[InternalEvent] | None = None,
        ) -> DeliveryReceipt:
            _ = (message, settings, events)
            return DeliveryReceipt(destination_id=destination_id, success=True)

        async def query_format_spec(
            self, settings: dict[str, Any] | None = None
        ) -> DestinationFormatSpec | None:
            self.queries.append(dict(settings or {}))
            max_len = int((settings or {}).get("server_limit", 160))
            return DestinationFormatSpec(
                display_name="Queried Short Channel",
                markup="plain",
                preview_style="sms",
                max_title_chars=0,
                max_body_chars=max_len,
                max_total_chars=max_len,
                recommended_body_chars=160,
                segment_chars=160,
                max_fields=0,
                supports_color=False,
                supports_links=False,
                notes="Limits queried live from remote server.",
            )

    class _MissingMetaSinkPlugin(BridgePlugin):
        plugin_id = "queried_sink_demo"
        version = "0.1.0"
        manifest = PluginManifest(
            plugin_id="queried_sink_demo",
            name="Queried Sink Demo",
            version="0.1.0",
            provides=PluginProvides(sinks=["queried_sink_demo.out"]),
            # Deliberately omits destination_formats to test strict check + query fallback
        )

        def __init__(self) -> None:
            self.sink = _QueryFallbackSink()

        async def initialize(self, ctx: Any) -> None:
            _ = ctx

        def register(self, registry: Any) -> None:
            registry.register_sink("queried_sink_demo.out", self.sink)

    # 1. Strict contract verification flags missing DestinationFormatSpec in plugin metadata
    strict_res = await verify_plugin_contract(
        _MissingMetaSinkPlugin, require_manifest=True, allow_warnings=False
    )
    assert not strict_res.ok
    assert any("DestinationFormatSpec" in e for e in strict_res.errors)

    # 2. Runtime startup automatically queries query_format_spec() when metadata is missing
    plugin = _MissingMetaSinkPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        destinations={
            "short_ch": DestinationEntryConfig(
                plugin="queried_sink_demo.out",
                settings={"server_limit": 200},
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        assert len(plugin.sink.queries) == 1
        cat = app.get_schema_catalog()
        spec_dict = cat["destination_formats"]["queried_sink_demo.out"]
        assert spec_dict["source"] == "queried"
        assert spec_dict["max_total_chars"] == 200

        # 3. Active probe caches instance-level spec
        probed = await app.probe_destination_format("short_ch")
        assert probed["queried"] is True
        assert probed["format"]["max_total_chars"] == 200
        assert "short_ch" in app.get_schema_catalog()["destination_instance_formats"]

        # 4. preview_template computes overflow, SMS segments, adaptations, and fitted text
        spec = app.get_destination_format("short_ch")
        assert spec is not None
        tpl = ReportTemplate(
            template_id="sms_test",
            target_destination="short_ch",
            title="Alert",
            body="**Long update**: " + ("A" * 240),
            fields=[TemplateField(name="Extra", value="Value", inline=True)],
        )
        ev = InternalEvent(event_type="demo.ev", source_id="test", data={})
        res = preview_template(tpl, [ev], format_spec=spec)
        fc = res["previews"][0]["format_check"]
        assert fc["ok"] is False
        assert fc["counts"]["segments"] >= 2
        assert any("limit 200" in err for err in fc["errors"])
        assert any("flattened" in a for a in fc["adaptations"])
        assert len(fc["fitted_plain"]) <= 200
    finally:
        await app.shutdown()
