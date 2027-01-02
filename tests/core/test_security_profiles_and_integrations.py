"""Tests for v3.6.0 Tiered Security Profiles & Open-Source Security Integrations."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, validate_http_deployment_security
from edbridge.core.backup import scrub_diagnostics_text
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    ConfigError,
    HttpInterfaceConfig,
    InterfacesConfig,
    expand_env_tree,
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


def test_file_backed_secret_references_confinement_and_masking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed_dir = tmp_path / "secrets"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    sec_file = allowed_dir / "discord_token"
    sec_file.write_text("my-super-secret-token\r\n", encoding="utf-8")
    outside_file = outside_dir / "etc_passwd"
    outside_file.write_text("root:x:0:0", encoding="utf-8")

    # Outside allowed secret dirs is ALWAYS rejected
    monkeypatch.setenv("EDBRIDGE_SECRET_DIRS", str(allowed_dir))
    with pytest.raises(ConfigError, match="outside allowed secret directories"):
        expand_env_vars(f"${{file:{outside_file}}}")

    # Resolves allowed file contents and strips trailing CRLF/LF
    assert expand_env_vars(f"${{file:{sec_file}}}") == "my-super-secret-token"
    assert expand_env_vars(f"Bearer ${{file:{sec_file}}}") == "Bearer my-super-secret-token"

    # Missing file falls back to default when :- is specified, else raises ConfigError
    missing = allowed_dir / "does_not_exist"
    assert expand_env_vars(f"${{file:{missing}:-fallback-val}}") == "fallback-val"
    with pytest.raises(ConfigError, match="Missing required secret file"):
        expand_env_vars(f"${{file:{missing}}}")

    # Directory path is rejected
    with pytest.raises(ConfigError, match="regular file"):
        expand_env_vars(f"${{file:{allowed_dir}}}")

    # Oversized >64 KiB file is rejected (bounded read)
    big_file = allowed_dir / "huge.bin"
    big_file.write_bytes(b"A" * 70_000)
    with pytest.raises(ConfigError, match="exceeds"):
        expand_env_vars(f"${{file:{big_file}}}")

    # Binary non-UTF8 file raises ConfigError cleanly
    bin_file = allowed_dir / "raw.bin"
    bin_file.write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(ConfigError, match="valid UTF-8"):
        expand_env_vars(f"${{file:{bin_file}}}")

    # expand_env_tree allows ${file:...} on secret fields & sensitive headers ONLY
    ok_tree = expand_env_tree(
        {
            "destinations": {
                "d1": {
                    "settings": {
                        "webhook_url": f"${{file:{sec_file}}}",
                        "extra_headers": {"Authorization": f"Bearer ${{file:{sec_file}}}"},
                    }
                }
            }
        }
    )
    assert ok_tree["destinations"]["d1"]["settings"]["webhook_url"] == "my-super-secret-token"
    assert (
        ok_tree["destinations"]["d1"]["settings"]["extra_headers"]["Authorization"]
        == "Bearer my-super-secret-token"
    )

    # Non-secret fields and public sections (even with key named 'token') MUST reject ${file:...}
    with pytest.raises(ConfigError, match="only permitted in secret fields"):
        expand_env_tree({"app": {"branding": {"app_title": f"${{file:{sec_file}}}"}}})
    with pytest.raises(ConfigError, match="only permitted in secret fields"):
        expand_env_tree({"templates": {"t1": {"token": f"${{file:{sec_file}}}"}}})
    with pytest.raises(ConfigError, match="only permitted in secret fields"):
        expand_env_tree({"campaigns": {"c1": {"variables": {"password": f"${{file:{sec_file}}}"}}}})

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
    assert "raw-scrape-secret" not in scrub_diagnostics_text("metrics_token=raw-scrape-secret")


def test_security_profiles_detection_reversibility_and_cli(tmp_path: Path) -> None:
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

    # Reversibility: hardened -> personal clears metrics_enabled & security_audit_log_path
    raw_rev: dict = {"app": {"database_path": str(tmp_path / "p.db")}}
    apply_security_profile_to_raw(raw_rev, "hardened")
    assert detect_security_profile(BridgeConfig.model_validate(raw_rev)) == "hardened"
    apply_security_profile_to_raw(raw_rev, "personal")
    rev_cfg = BridgeConfig.model_validate(raw_rev)
    assert rev_cfg.interfaces.http.metrics_enabled is False
    assert rev_cfg.app.security_audit_log_path == ""
    assert detect_security_profile(rev_cfg) == "personal"

    # Custom deviation (e.g. hardened with metrics disabled or personal with metrics enabled)
    raw_custom: dict = {"app": {"database_path": str(tmp_path / "p.db")}}
    apply_security_profile_to_raw(raw_custom, "hardened")
    raw_custom["interfaces"]["http"]["metrics_enabled"] = False
    assert detect_security_profile(BridgeConfig.model_validate(raw_custom)) == "custom"

    # CLI security-profile apply fails closed without admin/token unless --keep-auth-mode / --force
    runner = CliRunner()
    res_blocked = runner.invoke(
        cli, ["security-profile", "apply", "shared", "--config", str(cfg_path)]
    )
    assert res_blocked.exit_code != 0
    assert "admin" in res_blocked.output.lower()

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
    assert reloaded.interfaces.http.auth_mode == "local"

    res_show = runner.invoke(cli, ["security-profile", "show", "--config", str(cfg_path)])
    assert res_show.exit_code == 0, res_show.output
    show_data = json.loads(res_show.output)
    assert len(show_data["profiles"]) == 3


@pytest.mark.asyncio
async def test_security_profile_api_audit_confinement_and_prometheus_metrics(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "cfg.yaml"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "sec.db"),
            security_audit_log_path="logs/audit.jsonl",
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
            assert (await client.get("/metrics")).status == 404

            # 2) Strict boolean checks reject string "false" across security routes
            r_bad_bool = await client.post(
                "/api/v1/security/profile",
                json={"profile": "hardened", "keep_auth_mode": "false"},
            )
            assert r_bad_bool.status == 400
            for bool_field in (
                "require_signed_bus",
                "delivery_retry_enabled",
                "update_check_enabled",
                "require_tls_for_remote_ingest",
            ):
                r_bad_f = await client.put("/api/v1/security", json={bool_field: "false"})
                assert r_bad_f.status == 400, f"Expected 400 for non-bool {bool_field}"

            # 3) HTTP audit path confinement rejects traversal, absolute paths, and non-log files
            for bad_path in ("../escape.jsonl", "/tmp/evil.jsonl", "config.yaml", ".env"):
                r_bad_audit = await client.put(
                    "/api/v1/security", json={"security_audit_log_path": bad_path}
                )
                assert r_bad_audit.status == 400, f"Expected 400 for {bad_path}"

            # Invalid 'viewer' role is rejected (prevents HTTP 500)
            r_viewer = await client.put(
                "/api/v1/security", json={"trusted_proxy_default_role": "viewer"}
            )
            assert r_viewer.status == 400

            # Explicit mismatched Bearer token on /metrics in local mode MUST return 401
            r_en_m = await client.put("/api/v1/security", json={"metrics_enabled": True})
            assert r_en_m.status == 200
            r_wrong_local = await client.get(
                "/metrics", headers={"Authorization": "Bearer wrong-tok"}
            )
            assert r_wrong_local.status == 401
            await client.put("/api/v1/security", json={"metrics_enabled": False})

            # 4) Anti-lockout guard: switching local -> hardened fails without admin user
            r_lockout = await client.post(
                "/api/v1/security/profile", json={"profile": "hardened"}
            )
            assert r_lockout.status == 400
            assert "admin" in (await r_lockout.json())["error"].lower()

            # 5) Create admin & member users, then switch to hardened cleanly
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

            # 6) Remote + hardened: GET /api/v1/security requires admin & masks token
            assert (await client.get("/api/v1/security")).status == 401
            r_sec = await client.get("/api/v1/security", headers=adm_cookie)
            assert r_sec.status == 200
            sec_body = await r_sec.json()
            assert sec_body["security_profile"]["active_profile"] == "hardened"
            assert sec_body["metrics_enabled"] is True
            assert sec_body["metrics_token_configured"] is True
            assert "prom-scrape-tok-999" not in json.dumps(sec_body)

            # 7) /metrics rejects unauth, wrong bearer, non-admin; accepts token & admin
            assert (await client.get("/metrics")).status == 401
            assert (
                await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
            ).status == 401
            assert (await client.get("/metrics", headers=mem_cookie)).status == 401

            r_tok = await client.get(
                "/metrics", headers={"Authorization": "Bearer prom-scrape-tok-999"}
            )
            assert r_tok.status == 200
            metrics_txt = await r_tok.text()
            assert 'security_profile="hardened"' in metrics_txt
            assert "edbridge_up 1" in metrics_txt
            assert "edbridge_audit_log_errors_total 0" in metrics_txt
            assert "edbridge_audit_log_dropped_total 0" in metrics_txt
            assert 'edbridge_outbox_items{status="dead_letter"}' in metrics_txt
            assert (
                'edbridge_security_events_total{event="security.profile_applied",outcome="success"}'
                in metrics_txt
            )

            assert (await client.get("/metrics", headers=adm_cookie)).status == 200

            # 8) Login failures/successes write non-blocking JSONL audit events (secret-scrubbed)
            assert (
                await client.post(
                    "/api/v1/auth/login",
                    json={"username": "secadmin", "password": "WrongPassword!"},
                )
            ).status == 401
            assert (
                await client.post(
                    "/api/v1/auth/login",
                    json={"username": "secadmin", "password": "StrongPass123!"},
                )
            ).status == 200

            bridge.audit.record(
                "test.scrub",
                actor="tester",
                detail={
                    "token": "top-secret-tok",
                    "msg": "failed https://hooks.slack.com/services/T1/B2/SecretWebhookVal",
                },
            )
            bridge.audit.flush()

            audit_path = tmp_path / "logs" / "audit.jsonl"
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
async def test_trusted_reverse_proxy_sso_fail_closed_disabled_user_and_xff(
    tmp_path: Path,
) -> None:
    audit_path = tmp_path / "sso-audit.jsonl"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "sso.db"),
            security_audit_log_path=str(audit_path),
        ),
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
        alice = await bridge.auth.create_user("alice", "AlicePass123!", role=Role.MEMBER)
        banned = await bridge.auth.create_user("banned", "BannedPass123!", role=Role.MEMBER)
        await bridge.auth.update_user(banned.user_id, disabled=True)

        web_app = create_web_app(bridge, api_token="", ui_enabled=False)
        async with TestClient(TestServer(web_app)) as client:
            # 1) Empty trusted_proxies MUST fail closed (ignore spoofed headers)
            assert (
                await client.get(
                    "/api/v1/status",
                    headers={"Remote-User": "eve", "Remote-Groups": "edbridge-admins"},
                )
            ).status == 401

            # 2) Trust 127.0.0.1 / ::1 (proxy peer IP in TestClient)
            bridge.config.interfaces.http.trusted_proxies = ["127.0.0.1/32", "::1/128"]

            # Pure proxy SSO with admin groups satisfies needs_setup & deployment guard
            assert await bridge.needs_setup() is False
            validate_http_deployment_security(
                host="0.0.0.0",
                auth_mode="remote",
                has_admin=False,
                proxy_sso_admin_configured=bridge.config.has_configured_proxy_sso_admin(),
            )

            # Disabled local user MUST be rejected even with admin group & different case!
            r_banned = await client.get(
                "/api/v1/status",
                headers={
                    "Remote-User": "BANNED",
                    "Remote-Groups": "edbridge-admins",
                    "X-Forwarded-For": "198.51.100.7, 127.0.0.1",
                },
            )
            assert r_banned.status == 401

            # Real client IP (198.51.100.7) is logged for Fail2ban — NOT the proxy IP (127.0.0.1)
            bridge.audit.flush()
            sso_lines = [
                json.loads(line)
                for line in audit_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            banned_ev = next(
                e
                for e in sso_lines
                if e["event"] == "auth.proxy_sso_denied" and e["actor"] == "BANNED"
            )
            assert banned_ev["remote_ip"] == "198.51.100.7"
            assert banned_ev["detail"]["reason"] == "user_disabled"

            # Unknown user with no matching group and default_role="none" -> rejected (401)
            assert (
                await client.get(
                    "/api/v1/status",
                    headers={"Remote-User": "stranger", "Remote-Groups": "random-group"},
                )
            ).status == 401

            # User in edbridge-admins group -> authenticated as Role.ADMIN with auth_source='proxy'
            r_adm = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "opsboss", "Remote-Groups": "users, edbridge-admins"},
            )
            assert r_adm.status == 200
            adm_data = await r_adm.json()
            assert adm_data["authenticated"] is True
            assert adm_data["auth_source"] == "proxy"
            assert adm_data["needs_setup"] is False
            assert adm_data["user"]["username"] == "opsboss"
            assert adm_data["user"]["role"] == "admin"

            # Case-insensitive DB match: 'Alice' resolves to local user 'alice'
            r_alice = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "Alice", "Remote-Groups": "other"},
            )
            assert r_alice.status == 200
            alice_data = await r_alice.json()
            assert alice_data["authenticated"] is True
            assert alice_data["user"]["user_id"] == alice.user_id
            assert alice_data["user"]["role"] == "member"

            # DB-backed proxy SSO SSE stream is revoked when close_auth_source('proxy') runs
            sub = bridge.stream_hub.subscribe(user_id=alice.user_id, auth_source="proxy")
            assert bridge.stream_hub.close_auth_source("proxy") == 1
            assert sub.closed is True

            # Operator group maps to Role.OPERATOR
            r_op = await client.get(
                "/api/v1/auth/status",
                headers={"Remote-User": "carol", "Remote-Groups": "edbridge-ops"},
            )
            assert r_op.status == 200
            op_data = await r_op.json()
            assert op_data["authenticated"] is True
            assert op_data["user"]["role"] == "operator"

            # Codex #1 regression: in auth_mode='local', trusted proxy with missing/denied SSO
            # MUST NOT fall through to local-admin!
            bridge.config.interfaces.http.auth_mode = "local"
            r_local_missing = await client.get("/api/v1/status")
            assert r_local_missing.status == 401
            r_local_denied = await client.get(
                "/api/v1/status",
                headers={"Remote-User": "stranger", "Remote-Groups": "nobody"},
            )
            assert r_local_denied.status == 401
    finally:
        await bridge.shutdown()
