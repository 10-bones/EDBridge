"""Tests for v3.6.0 Tiered Security Profiles & Open-Source Security Integrations."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    ConfigError,
    HttpInterfaceConfig,
    InterfacesConfig,
    expand_env_vars,
    load_config,
)
from edbridge.core.config_manager import MASK_SENTINEL, mask_secrets
from edbridge.core.security_profiles import (
    apply_security_profile_to_raw,
    detect_security_profile,
)
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_core_plugins


def test_file_backed_secret_references_and_masking(tmp_path: Path) -> None:
    sec_file = tmp_path / "discord_token"
    sec_file.write_text("my-super-secret-token\r\n", encoding="utf-8")

    # Resolves file contents and strips trailing CRLF/LF
    assert expand_env_vars(f"${{file:{sec_file}}}") == "my-super-secret-token"
    assert expand_env_vars(f"Bearer ${{file:{sec_file}}}") == "Bearer my-super-secret-token"

    # Missing file falls back to default when :- is specified, else raises ConfigError
    missing = tmp_path / "does_not_exist"
    assert expand_env_vars(f"${{file:{missing}:-fallback-val}}") == "fallback-val"
    with pytest.raises(ConfigError, match="Missing required secret file"):
        expand_env_vars(f"${{file:{missing}}}")

    # Directory path is rejected
    with pytest.raises(ConfigError, match="regular file"):
        expand_env_vars(f"${{file:{tmp_path}}}")

    # Oversized >64 KiB file is rejected
    big_file = tmp_path / "huge.bin"
    big_file.write_bytes(b"A" * 70_000)
    with pytest.raises(ConfigError, match="exceeds"):
        expand_env_vars(f"${{file:{big_file}}}")

    # mask_secrets preserves pure ${file:...} placeholders and masks raw metrics_token
    masked = mask_secrets(
        {
            "interfaces": {
                "http": {
                    "metrics_token": "raw-scrape-secret",
                    "api_token": f"${{file:{sec_file}}}",
                }
            }
        }
    )
    assert masked["interfaces"]["http"]["metrics_token"] == MASK_SENTINEL
    assert masked["interfaces"]["http"]["api_token"] == f"${{file:{sec_file}}}"


def test_security_profiles_detection_and_cli(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"app": {"database_path": str(tmp_path / "p.db")}}),
        encoding="utf-8",
    )

    for pid in ("personal", "shared", "hardened"):
        raw: dict = {"app": {"database_path": str(tmp_path / "p.db")}}
        apply_security_profile_to_raw(raw, pid)
        cfg = BridgeConfig.model_validate(raw)
        assert detect_security_profile(cfg) == pid

    # Custom deviation (e.g. hardened with metrics disabled or HTTPS relaxed) -> 'custom'
    raw_custom: dict = {"app": {"database_path": str(tmp_path / "p.db")}}
    apply_security_profile_to_raw(raw_custom, "hardened")
    raw_custom["interfaces"]["http"]["metrics_enabled"] = False
    assert detect_security_profile(BridgeConfig.model_validate(raw_custom)) == "custom"

    # CLI security-profile show & apply
    runner = CliRunner()
    res_apply = runner.invoke(
        cli,
        ["security-profile", "apply", "hardened", "--keep-auth-mode", "--config", str(cfg_path)],
    )
    assert res_apply.exit_code == 0, res_apply.output
    data = json.loads(res_apply.output)
    assert data["ok"] is True
    assert data["applied_profile"] == "hardened"
    reloaded = load_config(cfg_path)
    assert reloaded.app.plugin_trust_mode == "strict"
    assert reloaded.interfaces.http.metrics_enabled is True
    assert reloaded.app.security_audit_log_path == "data/security-audit.jsonl"
    assert reloaded.interfaces.http.auth_mode == "local"  # preserved by --keep-auth-mode

    res_show = runner.invoke(cli, ["security-profile", "show", "--config", str(cfg_path)])
    assert res_show.exit_code == 0, res_show.output
    show_data = json.loads(res_show.output)
    assert len(show_data["profiles"]) == 3


@pytest.mark.asyncio
async def test_security_profile_api_audit_log_and_prometheus_metrics(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    cfg_path = tmp_path / "cfg.yaml"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "sec.db"),
            security_audit_log_path=str(audit_path),
        ),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                auth_mode="local",
                metrics_enabled=False,
                metrics_token="prom-scrape-tok-999",
            )
        ),
    )
    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    bridge = BridgeApp(
        load_config(cfg_path),
        config_path=cfg_path,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        web_app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app)) as client:
            # 1) /metrics returns 404 when disabled
            r_off = await client.get("/metrics")
            assert r_off.status == 404

            # 2) Anti-lockout guard: switching local -> hardened fails without admin user
            r_lockout = await client.post(
                "/api/v1/security/profile", json={"profile": "hardened"}
            )
            assert r_lockout.status == 400
            assert "admin" in (await r_lockout.json())["error"].lower()

            # 3) Create an admin & member user, then switch to hardened cleanly
            admin = await bridge.auth.create_user("secadmin", "StrongPass123!", role=Role.ADMIN)
            member = await bridge.auth.create_user("secmem", "StrongPass123!", role=Role.MEMBER)
            adm_cookie = {
                "Cookie": f"edbridge_session={await bridge.auth.create_session(admin.user_id)}"
            }
            mem_cookie = {
                "Cookie": f"edbridge_session={await bridge.auth.create_session(member.user_id)}"
            }

            r_apply = await client.post(
                "/api/v1/security/profile", json={"profile": "hardened"}
            )
            assert r_apply.status == 200
            applied = await r_apply.json()
            assert applied["applied_profile"] == "hardened"
            assert applied["active_profile"] == "hardened"

            # 4) Now in remote + hardened mode: GET /api/v1/security requires admin & masks token
            assert (await client.get("/api/v1/security")).status == 401
            r_sec = await client.get("/api/v1/security", headers=adm_cookie)
            assert r_sec.status == 200
            sec_body = await r_sec.json()
            assert sec_body["security_profile"]["active_profile"] == "hardened"
            assert sec_body["metrics_enabled"] is True
            assert sec_body["metrics_token_configured"] is True
            assert "prom-scrape-tok-999" not in json.dumps(sec_body)

            # 5) /metrics rejects unauth, wrong bearer, and non-admin member; accepts token & admin
            assert (await client.get("/metrics")).status == 401
            assert (
                await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
            ).status == 401
            assert (await client.get("/metrics", headers=mem_cookie)).status == 401

            r_tok = await client.get(
                "/metrics", headers={"Authorization": "Bearer prom-scrape-tok-999"}
            )
            assert r_tok.status == 200
            assert "text/plain" in r_tok.headers["Content-Type"]
            metrics_txt = await r_tok.text()
            assert 'security_profile="hardened"' in metrics_txt
            assert "edbridge_up 1" in metrics_txt
            assert 'edbridge_outbox_items{status="dead_letter"}' in metrics_txt
            assert 'edbridge_deliveries_sent_total{outcome="delivered"}' in metrics_txt
            assert (
                'edbridge_security_events_total{event="security.profile_applied",outcome="success"}'
                in metrics_txt
            )

            r_adm_m = await client.get("/metrics", headers=adm_cookie)
            assert r_adm_m.status == 200

            # 6) Failed & successful logins write structured JSONL audit events (secret-scrubbed)
            r_bad_login = await client.post(
                "/api/v1/auth/login",
                json={"username": "secadmin", "password": "WrongPassword!"},
            )
            assert r_bad_login.status == 401
            r_ok_login = await client.post(
                "/api/v1/auth/login",
                json={"username": "secadmin", "password": "StrongPass123!"},
            )
            assert r_ok_login.status == 200

            # Verify JSONL audit file contents & secret scrubbing
            bridge.audit.record(
                "test.scrub",
                actor="tester",
                detail={
                    "token": "top-secret-tok",
                    "msg": "failed https://hooks.slack.com/services/T1/B2/SecretWebhookVal",
                },
            )
            lines = [
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            events = {(e["event"], e["outcome"]) for e in lines}
            assert ("security.profile_applied", "success") in events
            assert ("auth.login_failed", "failure") in events
            assert ("auth.login_success", "success") in events
            assert ("metrics.unauthorized", "failure") in events
            raw_audit_txt = audit_path.read_text(encoding="utf-8")
            assert "WrongPassword!" not in raw_audit_txt
            assert "top-secret-tok" not in raw_audit_txt
            assert "SecretWebhookVal" not in raw_audit_txt
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_trusted_reverse_proxy_sso_fail_closed_and_group_mapping(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "sso.db")),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                auth_mode="remote",
                trusted_proxies=[],  # empty -> must fail closed even when enabled
                trusted_proxy_auth_enabled=True,
                trusted_proxy_user_header="Remote-User",
                trusted_proxy_groups_header="Remote-Groups",
                trusted_proxy_admin_groups=["edbridge-admins"],
                trusted_proxy_operator_groups=["edbridge-ops"],
                trusted_proxy_default_role="none",
            )
        ),
    )
    bridge = BridgeApp(cfg, plugins=get_core_plugins(), discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.auth.create_user("alice", "AlicePass123!", role=Role.MEMBER)
        web_app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app)) as client:
            # 1) Empty trusted_proxies MUST fail closed (ignore spoofed headers)
            r_spoof = await client.get(
                "/api/v1/status",
                headers={"Remote-User": "eve", "Remote-Groups": "edbridge-admins"},
            )
            assert r_spoof.status == 401

            # 2) Trust 127.0.0.1 / ::1 (proxy peer IP in TestClient)
            bridge.config.interfaces.http.trusted_proxies = ["127.0.0.1/32", "::1/128"]

            # Unknown user with no matching group and default_role="none" -> rejected (401)
            r_unmatched = await client.get(
                "/api/v1/status",
                headers={"Remote-User": "stranger", "Remote-Groups": "random-group"},
            )
            assert r_unmatched.status == 401

            # User in edbridge-admins group -> authenticated as Role.ADMIN
            r_adm = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "opsboss", "Remote-Groups": "users, edbridge-admins"},
            )
            assert r_adm.status == 200
            adm_data = await r_adm.json()
            assert adm_data["authenticated"] is True
            assert adm_data["user"]["username"] == "opsboss"
            assert adm_data["user"]["role"] == "admin"

            # Existing DB user 'alice' without admin group inherits DB role ('member')
            r_alice = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "alice", "Remote-Groups": "other"},
            )
            assert r_alice.status == 200
            alice_data = await r_alice.json()
            assert alice_data["authenticated"] is True
            assert alice_data["user"]["username"] == "alice"
            assert alice_data["user"]["role"] == "member"

            # Operator group maps to Role.OPERATOR
            r_op = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "carol", "Remote-Groups": "edbridge-ops"},
            )
            assert r_op.status == 200
            op_data = await r_op.json()
            assert op_data["authenticated"] is True
            assert op_data["user"]["role"] == "operator"
    finally:
        await bridge.shutdown()
