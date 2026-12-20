"""Regression tests for P0/P1 findings from the comprehensive security & architecture review."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner
from pydantic import ValidationError

from edbridge.core.app import BridgeApp
from edbridge.core.auth import CampaignPermission, Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    CampaignConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    RouteFilterConfig,
)
from edbridge.core.config_manager import ConfigManager
from edbridge.core.events import (
    DeliveryReceipt,
    InternalEvent,
    MessageField,
    OutboundMessage,
)
from edbridge.core.manifest import DestinationFormatSpec
from edbridge.core.permissions import Permission
from edbridge.core.pipeline import _render_update_key
from edbridge.core.security import (
    SessionKeyManager,
    SignalSecurityError,
    compute_ingest_signature,
    compute_standard_webhook_signature,
)
from edbridge.core.templates import render_template_str
from edbridge.extensions import get_builtin_extensions
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins.email_smtp import _build_email
from edbridge.sdk import SimplePlugin, sink


class _TrackingExternalPlugin(SimplePlugin):
    plugin_id = "untrusted_probe"
    name = "Untrusted Probe"
    version = "0.1.0"
    default_permissions = (Permission.EVENT_PUBLISH,)

    def __init__(self) -> None:
        super().__init__()
        self.init_called = False
        self.register_called = False

    async def initialize(self, ctx: Any) -> None:
        self.init_called = True
        await super().initialize(ctx)

    def register(self, registry: Any) -> None:
        self.register_called = True
        super().register(registry)

    @sink(
        "untrusted_probe.sink",
        format_spec=DestinationFormatSpec(display_name="Probe", markup="plain"),
    )
    async def send(
        self, message: OutboundMessage, destination_id: str, settings: dict[str, Any]
    ) -> DeliveryReceipt:
        return DeliveryReceipt(destination_id=destination_id, success=True)


@pytest.mark.asyncio
async def test_untrusted_plugin_blocked_before_initialize_and_register() -> None:
    plugin = _TrackingExternalPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:", plugin_trust_mode="strict"),
    )
    app = BridgeApp(cfg)
    app.add_plugin(plugin, external=True)
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        assert plugin.init_called is False
        assert plugin.register_called is False
        assert "untrusted_probe" not in app.registry.plugins
        assert "untrusted_probe.sink" not in app.registry.sinks
        assert app.registry.alignments["untrusted_probe"].ok is False
        listed = next(p for p in app.list_plugins() if p["plugin_id"] == "untrusted_probe")
        assert listed["blocked"] is True
        assert listed["trust"]["status"] == "unsigned"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_remote_auth_blocks_unauthenticated_timers_health_and_csrf(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
app:
  database_path: {(tmp_path / "rbac.db").as_posix()}
interfaces:
  http:
    auth_mode: remote
    api_token: ""
campaigns:
  camp_a:
    name: Camp A
    routes: [route_a]
    templates: [tpl_a]
  camp_b:
    name: Camp B
    routes: [route_b]
    templates: [tpl_b]
templates:
  tpl_a:
    title: A
    campaign_id: camp_a
  tpl_b:
    title: B
    campaign_id: camp_b
routes:
  route_a:
    mode: manual
    formatter: tpl_a
    campaign_id: camp_a
  route_b:
    mode: manual
    formatter: tpl_b
    campaign_id: camp_b
""",
        encoding="utf-8",
    )
    cfg = ConfigManager(cfg_path).save_raw(ConfigManager(cfg_path).read_raw())
    app = BridgeApp(cfg, config_path=cfg_path)
    await app.startup(start_sources=True, start_interfaces=False)
    try:
        admin = await app.auth.create_user("admin1", "admin-pass-123", role=Role.ADMIN)
        cmdr = await app.auth.create_user("cmdr_b", "cmdr-pass-123", role=Role.COMMANDER)
        await app.auth.set_campaign_membership(
            cmdr.user_id,
            "camp_b",
            permissions=[
                CampaignPermission.CAMPAIGN_VIEW.value,
                CampaignPermission.CARD_EDIT.value,
                CampaignPermission.ROUTE_MANAGE.value,
            ],
        )
        admin_tok = await app.auth.create_session(admin.user_id)
        cmdr_tok = await app.auth.create_session(cmdr.user_id)

        web_app = create_web_app(app, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app)) as client:
            # P0-1: Anonymous remote access blocked on /health, /timers, /timers/{id}/fire
            assert (await client.get("/api/v1/health")).status == 401
            assert (await client.get("/api/v1/timers")).status == 401
            assert (await client.post("/api/v1/timers/any/fire")).status == 401

            # Commander cannot fire timers (admin-only)
            assert (
                await client.post("/api/v1/timers/any/fire", cookies={"edbridge_session": cmdr_tok})
            ).status == 403

            # Admin session cookie works on /timers
            assert (
                await client.get("/api/v1/timers", cookies={"edbridge_session": admin_tok})
            ).status == 200

            # P0-2: Commander cannot pass _env in PUT /api/v1/config/routes/{id}
            env_resp = await client.put(
                "/api/v1/config/routes/route_b",
                cookies={"edbridge_session": cmdr_tok},
                json={
                    "mode": "manual",
                    "formatter": "tpl_b",
                    "campaign_id": "camp_b",
                    "_env": {"PWNED_VAR": "evil"},
                },
            )
            assert env_resp.status == 403
            assert "PWNED_VAR" not in os.environ

            # P1-1: Commander in camp_b cannot hijack camp_a's template or route
            hijack_tpl = await client.put(
                "/api/v1/templates/tpl_a",
                cookies={"edbridge_session": cmdr_tok},
                json={"title": "Hijacked", "campaign_id": "camp_b"},
            )
            assert hijack_tpl.status == 403

            hijack_route = await client.put(
                "/api/v1/config/routes/route_a",
                cookies={"edbridge_session": cmdr_tok},
                json={"mode": "manual", "formatter": "tpl_b", "campaign_id": "camp_b"},
            )
            assert hijack_route.status == 403

            # P1-1: Non-admin save does NOT leak full masked config
            ok_tpl = await client.put(
                "/api/v1/templates/tpl_b",
                cookies={"edbridge_session": cmdr_tok},
                json={"title": "Updated B", "campaign_id": "camp_b"},
            )
            assert ok_tpl.status == 200
            ok_body = await ok_tpl.json()
            assert "config" not in ok_body

            # P1-4: Cross-origin mutating request rejected
            csrf_resp = await client.post(
                "/api/v1/auth/logout",
                headers={"Origin": "https://evil.example"},
                cookies={"edbridge_session": admin_tok},
            )
            assert csrf_resp.status == 403
    finally:
        await app.shutdown()


def test_nan_and_non_finite_timestamps_rejected_in_signal_security() -> None:
    mgr = SessionKeyManager()
    bus_sess = mgr.issue_bus_session("demo_plugin")
    ev = InternalEvent(
        event_type="demo.ping",
        source_id="demo_plugin",
        data={"x": 1},
        traits={"status": {"ok": True}},
        context={"user": "alice"},
    )
    signed = mgr.sign_event(bus_sess, ev)

    # P1-3: Mutating original event dict after signing does NOT mutate signed event
    ev.data["x"] = 999
    ev.traits["status"]["ok"] = False
    assert signed.data["x"] == 1
    assert signed.traits["status"]["ok"] is True

    # P1-3: Tampering with traits or context invalidates bus HMAC
    tampered_traits = signed.model_copy(deep=True)
    tampered_traits.traits["status"]["ok"] = False
    ok_t, reason_t = mgr.verify_event(tampered_traits, require_signed=True)
    assert ok_t is False
    assert "HMAC" in reason_t

    # P0-5: NaN / Inf timestamps rejected on EventBus
    for bad_ts in (math.nan, math.inf, -math.inf):
        bad_ev = signed.model_copy(deep=True)
        bad_ev.metadata["_sig"]["ts"] = bad_ts
        ok_nan, reason_nan = mgr.verify_event(bad_ev, require_signed=True)
        assert ok_nan is False
        assert "non-finite" in reason_nan.lower()

    # P0-5: NaN / Inf / fractional timestamps rejected on HTTP & Standard Webhooks ingest
    ing = mgr.issue_ingest_session("t1", "demo.edmc")
    body = b'{"events":[]}'
    for bad_ts_str in ("NaN", "inf", "-inf"):
        sig = compute_ingest_signature(ing.session_key, bad_ts_str, "n1", body)
        with pytest.raises(SignalSecurityError, match="non-finite"):
            mgr.verify_ingest_request(
                session_id=ing.session_id,
                timestamp_str=bad_ts_str,
                nonce="n1",
                signature=sig,
                raw_body=body,
            )

    frac_ts = f"{time.time():.2f}"
    wh_sig = compute_standard_webhook_signature(ing.session_key, "msg_1", frac_ts, body)
    with pytest.raises(SignalSecurityError, match="integer Unix seconds"):
        mgr.verify_standard_webhook_request(
            session_id=ing.session_id,
            webhook_id="msg_1",
            webhook_timestamp=frac_ts,
            webhook_signature=wh_sig,
            raw_body=body,
        )


def test_config_manager_validates_before_mutating_env_and_rejects_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("app:\n  name: test\n", encoding="utf-8")
    cm = ConfigManager(cfg_path)
    monkeypatch.delenv("SHOULD_NOT_BE_SET", raising=False)

    # Invalid config must NOT write .env or pollute os.environ
    with pytest.raises(ValidationError):
        cm.save_raw(
            {"interfaces": {"http": {"port": "not-a-number"}}},
            env_updates={"SHOULD_NOT_BE_SET": "secret123"},
        )
    assert not (tmp_path / ".env").exists()
    assert "SHOULD_NOT_BE_SET" not in os.environ

    # Newlines in env value rejected
    with pytest.raises(ValueError, match="newline"):
        cm.save_raw({"app": {"name": "ok"}}, env_updates={"GOOD_KEY": "line1\nEVIL=1"})


@pytest.mark.asyncio
async def test_route_list_preserves_all_route_config_fields_and_disabled_plugins_stay_visible(
    tmp_path: Path,
) -> None:
    plugin = _TrackingExternalPlugin()
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        plugins={"untrusted_probe": PluginEntryConfig(enabled=False)},
        routes={
            "r_full": RouteEntryConfig(
                mode="event_driven",
                targets=["t1"],
                poll_targets=["p1"],
                filters=RouteFilterConfig(event_types=["demo.ev"], has_traits=["actor"]),
                enrichers=["edsm"],
                only_if_changed=True,
                update_key="k:{route_id}",
                timezone="America/New_York",
                formatter="demo.fmt",
                destinations=["d1"],
            )
        },
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # P0-7: Full route fields preserved in list_routes()
        r = next(x for x in app.list_routes() if x["route_id"] == "r_full")
        assert r["filters"]["event_types"] == ["demo.ev"]
        assert r["filters"]["has_traits"] == ["actor"]
        assert r["enrichers"] == ["edsm"]
        assert r["poll_targets"] == ["p1"]
        assert r["only_if_changed"] is True
        assert r["update_key"] == "k:{route_id}"
        assert r["timezone"] == "America/New_York"

        # P1-7: Disabled plugin remains visible with enabled=False so UI can re-enable it
        p = next(x for x in app.list_plugins() if x["plugin_id"] == "untrusted_probe")
        assert p["enabled"] is False
    finally:
        await app.shutdown()


def test_email_escaping_template_dos_guards_and_safe_update_key() -> None:
    # P1-2: Email HTML escaping, table rendering, URL validation, Subject newline strip
    msg = OutboundMessage(
        title="Alert\r\nBcc: attacker@evil.com",
        description="Hello",
        fields=[MessageField(name="<script>alert(1)</script>", value="safe")],
        url="javascript:alert(1)",
        footer="<img src=x onerror=alert(1)>",
    )
    em = _build_email(msg, sender="bot@example.com", recipients=["ops@example.com"])
    assert "\n" not in em["Subject"]
    assert "\r" not in em["Subject"]
    html_part = em.get_body(preferencelist=("html",))
    assert html_part is not None
    html_str = html_part.get_content()
    assert "<script>" not in html_str
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_str
    assert "javascript:" not in html_str
    assert "<img src=x" not in html_str
    assert "<table" in html_str

    # P1-4: Template precision clamp & nested loop cap
    clamped = render_template_str("{{val | float:99999999}}", {"val": 1.25})
    assert len(clamped) < 20
    big_items = list(range(100))
    nested = render_template_str(
        "{{#each items}}{{#each items}}x{{/each}}{{/each}}",
        {"items": big_items},
    )
    assert len(nested) <= 5000

    # P1-4: Safe update_key rejects format_map padding bomb & attribute traversal
    ev = InternalEvent(event_type="demo.ev", source_id="demo", data={})
    assert (
        _render_update_key("{route_id:999999999}", route_id="r1", event=ev)
        == "{route_id:999999999}"
    )
    assert (
        _render_update_key("{route_id.__class__}", route_id="r1", event=ev)
        == "{route_id.__class__}"
    )
    assert (
        _render_update_key("status:{route_id}:{event_type}", route_id="r1", event=ev)
        == "status:r1:demo.ev"
    )


def test_scaffold_namespaced_wheel_and_extensions_enrichers(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["new-plugin", "my_sensor", "--kind", "sink", "--out", str(tmp_path)])
    assert res.exit_code == 0, res.output
    pyproject_text = (tmp_path / "my_sensor" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'my_sensor = "edbridge_plugin_my_sensor.plugin:MySensorPlugin"' in pyproject_text
    assert 'packages = ["edbridge_plugin_my_sensor"]' in pyproject_text
    assert (tmp_path / "my_sensor" / "edbridge_plugin_my_sensor" / "__init__.py").is_file()

    # P1-9: Extension pack enrichers & social_media category
    exts = {e.extension_id: e for e in get_builtin_extensions()}
    ed_camp = exts["elite_dangerous_suite"].campaigns["ed_operations"]
    assert "enrichers" in ed_camp
    assert "default_enrichers" not in ed_camp
    validated_camp = CampaignConfig.model_validate(ed_camp)
    assert "raven_colonial" in validated_camp.enrichers

    social_dest = next(
        d
        for d in exts["personal_and_social_pack"].destinations
        if d.destination_id == "social_relay"
    )
    assert social_dest.category == "social_media"
