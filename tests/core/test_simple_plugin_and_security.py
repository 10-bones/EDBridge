"""Tests for SimplePlugin, open standards, signed plugin registry, and anti-hijack sessions."""

from __future__ import annotations

import asyncio
import json
import time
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
    RouteEntryConfig,
    TargetEntryConfig,
)
from edbridge.core.security import (
    RegistrySigner,
    SessionKeyManager,
    SignalSecurityError,
    build_signed_ingest_headers,
    hkdf_sha256,
)
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.sdk import (
    DeliveryReceipt,
    DestinationCategory,
    DestinationFormatSpec,
    InternalEvent,
    OutboundMessage,
    Permission,
    SimplePlugin,
    Target,
    enricher,
    export_manifest_json_schema,
    formatter,
    ingestor,
    poller,
    sink,
)
from edbridge.sdk.testing import load_plugin_from_spec, verify_plugin_contract


class _DemoSimplePlugin(SimplePlugin):
    plugin_id = "demo_simple"
    name = "Demo Simple"
    version = "0.2.0"
    description = "End-to-end SimplePlugin fixture."
    author = "Test Author"
    license = "MIT"
    tags = ("test", "simple")
    default_permissions = (Permission.EVENT_PUBLISH, Permission.STATE_READ)

    def __init__(self) -> None:
        super().__init__()
        self.delivered: list[OutboundMessage] = []
        self.ingested: list[dict[str, Any]] = []
        self.started = False

    async def start(self) -> None:
        self.started = True

    @poller("demo_simple.feed", schema={"type": "object", "properties": {"x": {"type": "string"}}})
    async def fetch(self, target: Target) -> list[InternalEvent]:
        return [
            InternalEvent(
                event_type="demo_simple.ping",
                source_id=self.plugin_id,
                target_id=target.target_id,
                data={"x": target.settings.get("x", "ok")},
            )
        ]

    @enricher("demo_simple.meta")
    async def enrich_meta(self, event: InternalEvent) -> dict[str, Any]:
        return {"enriched": True, "val": event.data.get("x")}

    @formatter("demo_simple.card")
    def format_card(self, event: InternalEvent) -> OutboundMessage:
        return OutboundMessage(
            title=f"Ping {event.data.get('x')}",
            description=str(event.context.get("demo_simple.meta")),
        )

    @sink(
        "demo_simple.out",
        category=DestinationCategory.AUTOMATION,
        format_spec=DestinationFormatSpec(
            display_name="Demo Out",
            markup="commonmark",
            preview_style="embed",
            max_title_chars=200,
            max_body_chars=2000,
            max_total_chars=2500,
            max_fields=10,
        ),
    )
    async def send_out(
        self, message: OutboundMessage, destination_id: str, settings: dict[str, Any]
    ) -> DeliveryReceipt:
        self.delivered.append(message)
        return DeliveryReceipt(destination_id=destination_id, success=True)

    @ingestor("demo_simple.ingress")
    async def handle_ingress(self, payload: dict[str, Any], target: Target) -> dict[str, Any]:
        self.ingested.append({"target": target.target_id, "payload": payload})
        return {"ok": True, "accepted": len(payload.get("events", []))}


@pytest.mark.asyncio
async def test_simple_plugin_passes_strict_contract_and_runs_pipeline() -> None:
    res = await verify_plugin_contract(
        _DemoSimplePlugin, require_manifest=True, allow_warnings=False
    )
    assert res.ok, f"errors={res.errors} warnings={res.warnings}"

    plugin = _DemoSimplePlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        targets={"t1": TargetEntryConfig(plugin="demo_simple.feed", settings={"x": "hello"})},
        destinations={"d1": DestinationEntryConfig(plugin="demo_simple.out")},
        routes={
            "r1": RouteEntryConfig(
                mode="manual",
                poll_targets=["t1"],
                enrichers=["demo_simple.meta"],
                formatter="demo_simple.card",
                destinations=["d1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        assert plugin.started is True
        exec_res = await app.trigger_route("r1", force=True)
        assert exec_res.status == "ok"
        assert len(plugin.delivered) == 1
        assert plugin.delivered[0].title == "Ping hello"
        assert "'enriched': True" in plugin.delivered[0].description
    finally:
        await app.shutdown()


def test_cloudevents_1_0_roundtrip_and_json_schema_2020_12() -> None:
    ev = InternalEvent(
        event_type="sensor.reading",
        source_id="sensor_plugin",
        target_id="node_1",
        data={"temp": 23.5},
        traits={"status": {"state": "nominal"}},
    )
    ce = ev.to_cloudevent()
    assert ce["specversion"] == "1.0"
    assert ce["id"] == ev.event_id
    assert ce["source"] == "sensor_plugin"
    assert ce["type"] == "sensor.reading"
    assert ce["subject"] == "node_1"
    assert ce["time"].endswith("Z")

    parsed = InternalEvent.from_cloudevent(ce)
    assert parsed.event_id == ev.event_id
    assert parsed.event_type == ev.event_type
    assert parsed.source_id == ev.source_id
    assert parsed.target_id == ev.target_id
    assert parsed.data == {"temp": 23.5}
    assert parsed.traits == {"status": {"state": "nominal"}}

    with pytest.raises(ValueError, match="specversion"):
        InternalEvent.from_cloudevent({"specversion": "0.3", "id": "1", "source": "s", "type": "t"})

    schema = export_manifest_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert "plugin_id" in schema["properties"]


@pytest.mark.parametrize("kind", ["source", "sink", "enricher", "full"])
def test_cli_new_plugin_scaffolds_strict_compliant_plugin(tmp_path: Path, kind: str) -> None:
    runner = CliRunner()
    slug = f"sample_{kind}"
    res = runner.invoke(
        cli,
        ["new-plugin", slug, "--kind", kind, "--out", str(tmp_path), "--author", "OSS Dev"],
    )
    assert res.exit_code == 0, res.output
    plugin_file = tmp_path / slug / "plugin.py"
    pyproject = tmp_path / slug / "pyproject.toml"
    assert plugin_file.is_file()
    assert '[project.entry-points."edbridge.plugins"]' in pyproject.read_text(encoding="utf-8")

    # Generated plugin must immediately pass verify-plugin --strict
    v_res = runner.invoke(cli, ["verify-plugin", str(plugin_file), "--strict"])
    assert v_res.exit_code == 0, v_res.output
    data = json.loads(v_res.output)
    assert data["ok"] is True
    assert data["plugin_id"] == slug


def test_registry_signer_detects_forgery_and_disk_tampering(tmp_path: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(cli, ["new-plugin", "signed_demo", "--out", str(tmp_path)]).exit_code == 0
    plugin_file = tmp_path / "signed_demo" / "plugin.py"

    # HKDF domain separation sanity check
    k1 = hkdf_sha256(b"master", 32, info=b"domain-a")
    k2 = hkdf_sha256(b"master", 32, info=b"domain-b")
    assert k1 != k2

    signer = RegistrySigner("super-secret-installation-key")
    cls = load_plugin_from_spec(str(plugin_file))
    record = signer.sign_plugin(cls)

    ok, reason = signer.verify_record(record, cls)
    assert ok is True, reason

    # 1. Forged signature detected
    forged = record.model_copy(update={"signature": "0" * 64})
    ok_forged, msg_forged = signer.verify_record(forged, cls)
    assert ok_forged is False
    assert "signature" in msg_forged.lower()

    # 2. Tampered code on disk detected
    plugin_file.write_text(
        plugin_file.read_text(encoding="utf-8") + "\n# injected malicious payload\n",
        encoding="utf-8",
    )
    cls_tampered = load_plugin_from_spec(str(plugin_file))
    ok_tampered, msg_tampered = signer.verify_record(record, cls_tampered)
    assert ok_tampered is False
    assert "hash changed" in msg_tampered.lower()


def test_bridge_app_enforces_signed_registry_strict_and_tamper_blocking(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    plugins_dir = tmp_path / "plugins"
    assert (
        runner.invoke(cli, ["new-plugin", "ext_alpha", "--out", str(plugins_dir)]).exit_code == 0
    )
    db_path = tmp_path / "edbridge.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"app:\n  database_path: {db_path.as_posix()}\n"
        f"  plugins_dir: {plugins_dir.as_posix()}\n"
        f"  plugin_trust_mode: strict\n",
        encoding="utf-8",
    )

    async def _boot_and_inspect(trust_mode: str) -> tuple[bool, list[str], str]:
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(db_path),
                plugins_dir=str(plugins_dir),
                plugin_trust_mode=trust_mode,  # type: ignore[arg-type]
            )
        )
        app = BridgeApp(cfg, discover_entrypoints=True, config_path=cfg_path)
        await app.startup(start_sources=True, start_interfaces=False)
        try:
            report = app.registry.alignments["ext_alpha"]
            pinfo = next(p for p in app.list_plugins() if p["plugin_id"] == "ext_alpha")
            return report.ok, list(report.errors), pinfo["trust"]["status"]
        finally:
            await app.shutdown()

    # 1. Unsigned external plugin blocked in strict mode
    ok1, errs1, status1 = asyncio.run(_boot_and_inspect("strict"))
    assert ok1 is False
    assert any("strict trust mode" in e for e in errs1)
    assert status1 == "unsigned"

    # 2. Sign plugin via `edbridge trust-plugin` CLI -> now starts cleanly in strict mode
    trust_res = runner.invoke(
        cli,
        ["trust-plugin", str(plugins_dir / "ext_alpha" / "plugin.py"), "-c", str(cfg_path)],
    )
    assert trust_res.exit_code == 0, trust_res.output
    list_res = runner.invoke(cli, ["trust-plugin", "--list", "-c", str(cfg_path)])
    assert "ext_alpha" in list_res.output

    ok2, errs2, status2 = asyncio.run(_boot_and_inspect("strict"))
    assert ok2 is True, errs2
    assert status2 == "signed"

    # 3. Tamper plugin on disk -> ALWAYS blocked, even in "warn" mode
    plugin_file = plugins_dir / "ext_alpha" / "plugin.py"
    plugin_file.write_text(
        plugin_file.read_text(encoding="utf-8") + "\n# unauthorized edit\n",
        encoding="utf-8",
    )
    ok3, errs3, status3 = asyncio.run(_boot_and_inspect("warn"))
    assert ok3 is False
    assert any("Signed registry verification failed" in e for e in errs3)
    assert status3 == "tampered"

    # 4. Revoke via CLI
    rev_res = runner.invoke(
        cli, ["trust-plugin", "--revoke", "ext_alpha", "-c", str(cfg_path)]
    )
    assert rev_res.exit_code == 0
    assert json.loads(rev_res.output)["found"] is True


@pytest.mark.asyncio
async def test_eventbus_anti_hijack_session_signing_and_replay_rejection() -> None:
    plugin = _DemoSimplePlugin()
    cfg = BridgeConfig(app=AppSettings(database_path=":memory:", require_signed_bus=True))
    app = BridgeApp(cfg, plugins=[plugin])
    received: list[InternalEvent] = []

    await app.startup(start_sources=True, start_interfaces=False)
    try:
        app.bus.subscribe("demo_simple.*", lambda ev: _append(received, ev), owner_id="test")
        assert plugin.ctx is not None
        assert plugin.ctx.bus.session_id is not None

        # 1. Legitimate signed signal via ScopedEventBus succeeds
        await plugin.ctx.bus.publish(
            InternalEvent(event_type="demo_simple.ok", source_id="demo_simple", data={"n": 1})
        )
        await app.bus.drain()
        assert len(received) == 1
        signed_event = received[0]
        assert "_sig" in signed_event.metadata

        # 2. Unsigned direct injection rejected
        with pytest.raises(SignalSecurityError, match="Unsigned"):
            await app.bus.publish(
                InternalEvent(event_type="demo_simple.hijack", source_id="attacker", data={"n": 99})
            )

        # 3. Replay of previously captured signed event rejected (monotonic sequence check)
        with pytest.raises(SignalSecurityError, match="Replayed"):
            await app.bus.publish(signed_event)

        # 4. Tampered payload with bumped seq rejected (HMAC mismatch)
        tampered_sig = {**signed_event.metadata["_sig"], "seq": 999}
        tampered = signed_event.model_copy(
            update={
                "data": {"n": 9999},
                "metadata": {**signed_event.metadata, "_sig": tampered_sig},
            }
        )
        with pytest.raises(SignalSecurityError, match="HMAC"):
            await app.bus.publish(tampered)

        # 5. Spoofed owner rejected
        spoofed_sig = {**signed_event.metadata["_sig"], "seq": 1000, "owner": "other_plugin"}
        spoofed = signed_event.model_copy(
            update={"metadata": {**signed_event.metadata, "_sig": spoofed_sig}}
        )
        with pytest.raises(SignalSecurityError, match="owner"):
            await app.bus.publish(spoofed)

        assert app.bus.rejected_count == 4
    finally:
        await app.shutdown()


async def _append(items: list[InternalEvent], ev: InternalEvent) -> None:
    items.append(ev)


@pytest.mark.asyncio
async def test_http_ingest_handshake_and_signed_batch_security() -> None:
    plugin = _DemoSimplePlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        targets={
            "strict_ing": TargetEntryConfig(
                plugin="demo_simple.ingress",
                settings={
                    "ingest_token": "secret-ingest-tok",
                    "require_signed_session": True,
                },
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=True, start_interfaces=False)
    web_app = create_web_app(app, ui_enabled=False)

    async with TestClient(TestServer(web_app)) as client:
        # 1. JSON Schema Draft 2020-12 endpoint works
        s_resp = await client.get("/api/v1/schemas/plugin-manifest.json")
        assert s_resp.status == 200
        s_data = await s_resp.json()
        assert s_data["$schema"] == "https://json-schema.org/draft/2020-12/schema"

        # 2. Unsigned Bearer POST is rejected when require_signed_session=True
        body_obj = {"source": "demo_simple.ingress", "events": [{"a": 1}]}
        raw_body = json.dumps(body_obj).encode("utf-8")
        legacy_resp = await client.post(
            "/api/v1/ingest/events",
            data=raw_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer secret-ingest-tok",
            },
        )
        assert legacy_resp.status == 401

        # 3. Handshake rejects bad token
        bad_hs = await client.post(
            "/api/v1/ingest/handshake",
            json={"source": "demo_simple.ingress"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert bad_hs.status == 401

        # 4. Valid handshake issues ephemeral session key
        hs = await client.post(
            "/api/v1/ingest/handshake",
            json={"source": "demo_simple.ingress"},
            headers={"Authorization": "Bearer secret-ingest-tok"},
        )
        assert hs.status == 200
        hs_data = await hs.json()
        assert hs_data["ok"] is True
        assert hs_data["signature_algorithm"] == "HMAC-SHA256"
        sid = hs_data["session_id"]
        skey = hs_data["session_key"]

        # 5. Properly signed request succeeds (without Bearer token!)
        signed_headers = {
            "Content-Type": "application/json",
            **build_signed_ingest_headers(sid, skey, raw_body),
        }
        ok_resp = await client.post(
            "/api/v1/ingest/events",
            data=raw_body,
            headers=signed_headers,
        )
        assert ok_resp.status == 200
        assert (await ok_resp.json())["accepted"] == 1
        assert len(plugin.ingested) == 1

        # 6. Exact replay of the same signed request is rejected (replayed nonce)
        replay_resp = await client.post(
            "/api/v1/ingest/events",
            data=raw_body,
            headers=signed_headers,
        )
        assert replay_resp.status == 401
        assert "replay" in (await replay_resp.json())["error"].lower()

        # 7. Tampered body with fresh signature headers for original body is rejected
        fresh_headers = {
            "Content-Type": "application/json",
            **build_signed_ingest_headers(sid, skey, raw_body),
        }
        tampered_payload = {"source": "demo_simple.ingress", "events": [{"a": 999}]}
        tampered_body = json.dumps(tampered_payload).encode("utf-8")
        tamper_resp = await client.post(
            "/api/v1/ingest/events",
            data=tampered_body,
            headers=fresh_headers,
        )
        assert tamper_resp.status == 401

        # 8. Stale timestamp outside ±120s window is rejected
        stale_headers = {
            "Content-Type": "application/json",
            **build_signed_ingest_headers(sid, skey, raw_body, timestamp=int(time.time()) - 500),
        }
        stale_resp = await client.post(
            "/api/v1/ingest/events",
            data=raw_body,
            headers=stale_headers,
        )
        assert stale_resp.status == 401

    await app.shutdown()


def test_session_key_manager_unit_revocation() -> None:
    mgr = SessionKeyManager()
    sess = mgr.issue_bus_session("p1")
    ev = InternalEvent(event_type="p1.tick", source_id="p1", data={"v": 1})
    signed = mgr.sign_event(sess, ev)
    mgr.revoke_bus_owner("p1")
    ok, reason = mgr.verify_event(signed, require_signed=True)
    assert ok is False
    assert "revoked" in reason.lower()
