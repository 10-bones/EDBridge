"""Tests for Stage 2: WAL-safe backup/restore archives and secret-scrubbed diagnostics."""

from __future__ import annotations

import asyncio
import hashlib
import json
import zipfile
from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.backup import (
    BACKUP_MANIFEST_FILENAME,
    create_backup_archive,
    inspect_backup_archive,
    restore_backup_archive,
    scrub_diagnostics_text,
)
from edbridge.core.config import (
    AiConfig,
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    DiscordAppInterfaceConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
)
from edbridge.core.state import StateStore
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE


@pytest.mark.asyncio
async def test_wal_active_backup_and_restore_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    env_path = tmp_path / ".env"
    db_path = tmp_path / "data" / "edbridge.db"
    cfg_path.write_text(
        yaml.safe_dump({"app": {"name": "wal-test", "database_path": "data/edbridge.db"}}),
        encoding="utf-8",
    )
    env_path.write_text("SECRET_TOKEN=super-secret-env-value\n", encoding="utf-8")

    store = StateStore(db_path)
    await store.initialize()
    try:
        # Write live data in WAL mode without closing or checkpointing
        await store.set_state("demo_plugin", "checkpoint", {"cursor": 42})
        await store.record_run(
            run_id="run-wal-1",
            route_id="demo_route",
            trigger_mode="manual",
            status="ok",
            events_in=3,
            messages_out=1,
            duration_ms=12.5,
        )
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.is_file() and wal_file.stat().st_size > 0
        out_zip = tmp_path / "backups" / "live-wal.zip"
        manifest = create_backup_archive(
            config_path=cfg_path,
            db_path=db_path,
            out_path=out_zip,
            include_env=False,
        )
    finally:
        await store.close()

    assert out_zip.is_file()
    assert manifest["includes_env"] is False
    assert set(manifest["files"].keys()) == {"edbridge.db", "config.yaml"}
    assert ".env" not in manifest["files"]

    inspected = inspect_backup_archive(out_zip)
    assert inspected == manifest

    # Restore to a clean directory and verify every row survived WAL snapshot
    restore_dir = tmp_path / "restored"
    restore_cfg = restore_dir / "config.yaml"
    restore_db = restore_dir / "data" / "edbridge.db"
    # Plant stale WAL/SHM sidecars at destination to ensure restore cleans them up
    restore_db.parent.mkdir(parents=True, exist_ok=True)
    Path(f"{restore_db}-wal").write_bytes(b"corrupt-stale-wal-bytes")
    Path(f"{restore_db}-shm").write_bytes(b"corrupt-stale-shm-bytes")

    res = restore_backup_archive(
        out_zip,
        config_path=restore_cfg,
        db_path=restore_db,
        force=False,
    )
    assert res["ok"] is True
    assert not Path(f"{restore_db}-wal").exists()
    assert not Path(f"{restore_db}-shm").exists()

    # Refuses overwrite without force=True
    with pytest.raises(FileExistsError):
        restore_backup_archive(
            out_zip,
            config_path=restore_cfg,
            db_path=restore_db,
            force=False,
        )

    restored_store = StateStore(restore_db)
    await restored_store.initialize()
    try:
        assert await restored_store.get_state("demo_plugin", "checkpoint") == {"cursor": 42}
        runs = await restored_store.get_run_history(limit=10)
        assert len(runs) == 1
        assert runs[0]["run_id"] == "run-wal-1"
    finally:
        await restored_store.close()


@pytest.mark.asyncio
async def test_backup_include_env_opt_in_and_restore_env_opt_in(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    env_path = tmp_path / ".env"
    db_path = tmp_path / "edbridge.db"
    cfg_path.write_text("app:\n  name: env-test\n", encoding="utf-8")
    env_path.write_text("EDBRIDGE_API_TOKEN=opt-in-env-secret\n", encoding="utf-8")

    store = StateStore(db_path)
    await store.initialize()
    await store.close()

    out_zip = tmp_path / "with-env.zip"
    manifest = create_backup_archive(
        config_path=cfg_path, db_path=db_path, out_path=out_zip, include_env=True
    )
    assert manifest["includes_env"] is True
    assert ".env" in manifest["files"]

    # Default restore skips .env unless restore_env=True
    dst1 = tmp_path / "r1"
    r1 = restore_backup_archive(
        out_zip, config_path=dst1 / "config.yaml", db_path=dst1 / "edbridge.db", restore_env=False
    )
    assert ".env" in r1["skipped_files"]
    assert not (dst1 / ".env").exists()

    # Explicit restore_env=True restores .env
    dst2 = tmp_path / "r2"
    r2 = restore_backup_archive(
        out_zip, config_path=dst2 / "config.yaml", db_path=dst2 / "edbridge.db", restore_env=True
    )
    assert ".env" in r2["restored_files"]
    assert (dst2 / ".env").read_text(encoding="utf-8") == "EDBRIDGE_API_TOKEN=opt-in-env-secret\n"


@pytest.mark.asyncio
async def test_inspect_and_restore_reject_malicious_or_tampered_archives(tmp_path: Path) -> None:
    # 1. Zip-slip traversal
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.txt", "pwned")
    with pytest.raises(ValueError, match="Unsafe backup archive entry"):
        inspect_backup_archive(slip_zip)

    # 2. Symlink entry
    sym_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("config.yaml")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ValueError, match="Symlink entry forbidden"):
        inspect_backup_archive(sym_zip)

    # 3. Unexpected extra file
    extra_zip = tmp_path / "extra.zip"
    with zipfile.ZipFile(extra_zip, "w") as zf:
        zf.writestr("evil.sh", "echo nope")
    with pytest.raises(ValueError, match="Unexpected entry"):
        inspect_backup_archive(extra_zip)

    # 4. Tampered checksum
    db_path = tmp_path / "good.db"
    store = StateStore(db_path)
    await store.initialize()
    await store.close()
    good_zip = tmp_path / "good.zip"
    create_backup_archive(config_path=None, db_path=db_path, out_path=good_zip)

    tampered_zip = tmp_path / "tampered.zip"
    with zipfile.ZipFile(good_zip, "r") as src, zipfile.ZipFile(tampered_zip, "w") as dst:
        for info in src.infolist():
            raw = src.read(info.filename)
            if info.filename == "edbridge.db":
                raw = raw[:-1] + bytes([raw[-1] ^ 0xFF])
            dst.writestr(info.filename, raw)
    with pytest.raises(ValueError, match="Checksum or size mismatch"):
        inspect_backup_archive(tampered_zip)

    # 5. Valid manifest SHA-256 over corrupt non-SQLite payload rejected by PRAGMA integrity_check
    corrupt_bytes = b"not a valid sqlite database file at all"
    corrupt_zip = tmp_path / "corrupt-sqlite.zip"
    corrupt_manifest = {
        "format_version": "1.0",
        "edbridge_version": "2.1.1",
        "created_at": "2026-12-23T00:00:00+00:00",
        "includes_env": False,
        "files": {
            "edbridge.db": {
                "sha256": hashlib.sha256(corrupt_bytes).hexdigest(),
                "size": len(corrupt_bytes),
            }
        },
    }
    with zipfile.ZipFile(corrupt_zip, "w") as zf:
        zf.writestr(BACKUP_MANIFEST_FILENAME, json.dumps(corrupt_manifest))
        zf.writestr("edbridge.db", corrupt_bytes)

    target_db = tmp_path / "live.db"
    target_db.write_bytes(b"original-untouched")
    with pytest.raises((ValueError, Exception)):
        restore_backup_archive(corrupt_zip, config_path=None, db_path=target_db, force=True)
    # Original file must remain completely untouched when staging integrity check fails
    assert target_db.read_bytes() == b"original-untouched"


def test_scrub_diagnostics_text_redacts_common_secret_patterns() -> None:
    raw = (
        "Failed POST https://discord.com/api/webhooks/123456789/AbCdEfGhIjKlMnOpQrSt "
        "and https://hooks.slack.com/services/T000/B000/SECRETZZZ "
        "and https://api.telegram.org/bot123456:TG_SECRET_TOKEN/sendMessage "
        "with Authorization: Bearer sk-live-secret-99999999 "
        "and https://admin:hunter2@internal.example/hook?api_key=QueryLeak99 "
        "bot_token=MTIzNDU2Nzg5.abcdef.ghijkl"
    )
    scrubbed = scrub_diagnostics_text(raw)
    for secret in (
        "AbCdEfGhIjKlMnOpQrSt",
        "SECRETZZZ",
        "TG_SECRET_TOKEN",
        "sk-live-secret-99999999",
        "hunter2",
        "QueryLeak99",
        "MTIzNDU2Nzg5.abcdef.ghijkl",
    ):
        assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed


@pytest.mark.asyncio
async def test_http_backup_and_diagnostics_rbac_scrubbing_and_headers(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    env_path = tmp_path / ".env"
    db_path = tmp_path / "edbridge.db"

    secret_webhook = "https://discord.com/api/webhooks/999999999/UltraSecretWebhookTokenXYZ"
    secret_ai_key = "sk-ai-super-secret-key-987654"
    secret_bot_tok = "BotSecretToken.Part2.Part3SuperLong"
    secret_api_tok = "admin-super-secret-api-token"
    secret_env_val = "ENV_ONLY_SECRET_DO_NOT_EXPORT"

    env_path.write_text(f"MY_PRIVATE_SECRET={secret_env_val}\n", encoding="utf-8")
    cfg = BridgeConfig(
        app=AppSettings(name="diag-test", database_path=str(db_path)),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                enabled=True,
                auth_mode="remote",
                api_token=secret_api_tok,
            ),
            discord_app=DiscordAppInterfaceConfig(
                enabled=False,
                bot_token=secret_bot_tok,
            ),
        ),
        ai=AiConfig(enabled=False, api_key=secret_ai_key),
        destinations={
            "ops_hook": DestinationEntryConfig(
                plugin="generic_webhook",
                settings={
                    "webhook_url": secret_webhook,
                    "placeholder_token": "${MY_PRIVATE_SECRET:-}",
                },
            )
        },
    )
    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )

    bridge = BridgeApp(cfg, config_path=cfg_path)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        # Plant error strings containing leaked credentials in run_history & outbox
        await bridge.state.record_run(
            run_id="run-err-1",
            route_id="r1",
            trigger_mode="manual",
            status="error",
            events_in=1,
            messages_out=0,
            duration_ms=5.0,
            error=f"POST {secret_webhook} failed with Bearer {secret_ai_key}",
        )
        member = await bridge.auth.create_user("pilot", "PilotPass123!", Role.MEMBER)
        member_tok = await bridge.auth.create_session(member.user_id)

        web_app = create_web_app(bridge, api_token=secret_api_tok)
        admin_hdrs = {"Authorization": f"Bearer {secret_api_tok}"}
        member_cookies = {SESSION_COOKIE: member_tok}

        async with TestClient(TestServer(web_app)) as client:
            # 1) Unauthenticated -> 401; non-admin -> 403
            for method, path in (
                ("GET", "/api/v1/diagnostics/bundle"),
                ("POST", "/api/v1/backup/export"),
            ):
                r_unauth = await client.request(method, path)
                assert r_unauth.status == 401
                r_member = await client.request(method, path, cookies=member_cookies)
                assert r_member.status == 403

            # 2) Admin GET /api/v1/diagnostics/bundle -> scrubbed JSON attachment
            r_diag = await client.get("/api/v1/diagnostics/bundle", headers=admin_hdrs)
            assert r_diag.status == 200
            assert r_diag.headers["Cache-Control"] == "no-store"
            assert "attachment;" in r_diag.headers["Content-Disposition"]
            diag_text = await r_diag.text()
            for secret in (
                secret_webhook,
                "UltraSecretWebhookTokenXYZ",
                secret_ai_key,
                secret_bot_tok,
                secret_api_tok,
                secret_env_val,
            ):
                assert secret not in diag_text, f"Leaked secret {secret!r} in diagnostics bundle!"
            diag_data = json.loads(diag_text)
            assert diag_data["edbridge_version"]
            assert diag_data["database"]["is_memory"] is False
            assert diag_data["recent_runs"][0]["run_id"] == "run-err-1"
            assert "[REDACTED]" in diag_data["recent_runs"][0]["error"]

            # 3) Admin POST /api/v1/backup/export -> valid WAL-safe ZIP, NEVER includes .env
            r_bak = await client.post("/api/v1/backup/export", headers=admin_hdrs)
            assert r_bak.status == 200
            assert r_bak.headers["Cache-Control"] == "no-store"
            assert r_bak.headers["X-Backup-Includes-Env"] == "false"
            assert "attachment;" in r_bak.headers["Content-Disposition"]
            zip_out = tmp_path / "downloaded.zip"
            zip_out.write_bytes(await r_bak.read())
            manifest = inspect_backup_archive(zip_out)
            assert manifest["includes_env"] is False
            assert ".env" not in manifest["files"]
            assert "edbridge.db" in manifest["files"]
            assert "config.yaml" in manifest["files"]
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_http_backup_export_rejects_memory_db() -> None:
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="local")),
    )
    bridge = BridgeApp(cfg)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        web_app = create_web_app(bridge)
        async with TestClient(TestServer(web_app)) as client:
            res = await client.post("/api/v1/backup/export")
            assert res.status == 400
            body = await res.json()
            assert "in-memory" in body["error"].lower()
            # Diagnostics still succeeds on :memory: DBs
            diag_res = await client.get("/api/v1/diagnostics/bundle")
            assert diag_res.status == 200
            diag = await diag_res.json()
            assert diag["database"]["is_memory"] is True
    finally:
        await bridge.shutdown()


def test_cli_backup_restore_and_diagnostics(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "cli.db"
    cfg_path.write_text(
        yaml.safe_dump({"app": {"name": "cli-backup-test", "database_path": str(db_path)}}),
        encoding="utf-8",
    )

    async def _seed_db(target_db: Path) -> None:
        store = StateStore(target_db)
        await store.initialize()
        await store.set_state("p1", "k1", {"val": 99})
        await store.close()

    asyncio.run(_seed_db(db_path))

    runner = CliRunner()
    archive_path = tmp_path / "out.zip"
    r_bak = runner.invoke(
        cli, ["backup", "--config", str(cfg_path), "--out", str(archive_path)]
    )
    assert r_bak.exit_code == 0, r_bak.output
    assert json.loads(r_bak.output)["ok"] is True

    # --inspect-only validates without touching files
    r_insp = runner.invoke(cli, ["restore", str(archive_path), "--inspect-only"])
    assert r_insp.exit_code == 0, r_insp.output
    assert json.loads(r_insp.output)["ok"] is True

    # Restore to new target paths
    restored_cfg = tmp_path / "new_dir" / "config.yaml"
    restored_db = tmp_path / "new_dir" / "cli.db"
    r_rest = runner.invoke(
        cli,
        [
            "restore",
            str(archive_path),
            "--config",
            str(restored_cfg),
            "--db-path",
            str(restored_db),
        ],
    )
    assert r_rest.exit_code == 0, r_rest.output
    assert json.loads(r_rest.output)["ok"] is True
    assert restored_cfg.is_file()
    assert restored_db.is_file()

    # Restore onto a brand-new directory where config.yaml doesn't exist yet
    # (verifies relative database_path inside archive config.yaml is honored automatically)
    rel_cfg = tmp_path / "rel_src" / "config.yaml"
    rel_db = tmp_path / "rel_src" / "custom_data" / "bridge.db"
    rel_cfg.parent.mkdir(parents=True)
    rel_cfg.write_text(
        yaml.safe_dump({"app": {"name": "rel-test", "database_path": "custom_data/bridge.db"}}),
        encoding="utf-8",
    )
    asyncio.run(_seed_db(rel_db))
    rel_zip = tmp_path / "rel.zip"
    assert (
        runner.invoke(cli, ["backup", "--config", str(rel_cfg), "--out", str(rel_zip)]).exit_code
        == 0
    )
    fresh_cfg = tmp_path / "fresh_machine" / "config.yaml"
    r_fresh = runner.invoke(cli, ["restore", str(rel_zip), "--config", str(fresh_cfg)])
    assert r_fresh.exit_code == 0, r_fresh.output
    assert (tmp_path / "fresh_machine" / "custom_data" / "bridge.db").is_file()

    # Diagnostics CLI exports scrubbed JSON
    diag_out = tmp_path / "diag.json"
    r_diag = runner.invoke(
        cli, ["diagnostics", "--config", str(cfg_path), "--out", str(diag_out)]
    )
    assert r_diag.exit_code == 0, r_diag.output
    diag_payload = json.loads(diag_out.read_text(encoding="utf-8"))
    assert diag_payload["status"]["name"] == "cli-backup-test"

    # Also verify build_diagnostics_bundle works cleanly directly
    assert "runtime" in diag_payload and "python_version" in diag_payload["runtime"]
