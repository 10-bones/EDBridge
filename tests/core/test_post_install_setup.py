"""Tests for Post-Install Guided Setup API (/api/v1/setup/pack-context & /api/v1/setup/apply)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import load_config
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE
from edbridge.plugins import get_core_plugins

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELITE_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-elite" / "src" / "edbridge_elite" / "pack"
)
_DEVOPS_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-devops" / "src" / "edbridge_devops" / "pack"
)


def _build_signed_ebpack(
    src_dir: Path, tmp_path: Path, name: str, priv_pem: str, publisher: str
) -> bytes:
    staged = tmp_path / f"{name}_src"
    shutil.copytree(src_dir, staged)
    sig = sign_pack_directory(staged, priv_pem, publisher=publisher)
    (staged / PACK_SIGNATURE_FILENAME).write_text(
        sig.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    out = tmp_path / f"{name}.ebpack"
    build_pack_archive(staged, out)
    return out.read_bytes()


async def _boot_pure_core(tmp_path: Path, *, auth_mode: str = "remote") -> BridgeApp:
    packs_dir = tmp_path / "packs"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "app": {
                    "database_path": str(tmp_path / "edbridge.db"),
                    "packs_dir": str(packs_dir),
                    "plugin_trust_mode": "strict",
                },
                "interfaces": {"http": {"auth_mode": auth_mode}},
            }
        ),
        encoding="utf-8",
    )
    app = BridgeApp(
        load_config(cfg_file),
        config_path=cfg_file,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    return app


@pytest.mark.asyncio
async def test_elite_post_install_setup_rbac_secrets_and_companion_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EDBRIDGE_INGEST_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("ED_CMDR_NAME", raising=False)
    monkeypatch.delenv("RAVEN_COLONIAL_API_KEY", raising=False)

    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    ebpack_bytes = _build_signed_ebpack(
        _ELITE_PACK_DIR, tmp_path, "elite_dangerous", priv_pem, "ED-Bridge Official"
    )

    app = await _boot_pure_core(tmp_path, auth_mode="remote")
    try:
        admin = await app.auth.create_user("admin", "adminpass123", role=Role.ADMIN)
        op = await app.auth.create_user("operator", "oppass123", role=Role.OPERATOR)
        admin_sess = await app.auth.create_session(admin.user_id)
        op_sess = await app.auth.create_session(op.user_id)

        await app.state.save_trusted_publisher(
            key_id=key_id, publisher="ED-Bridge Official", public_key_pem=pub_pem
        )
        inst = await app.install_ebpack(ebpack_bytes, overwrite=True)
        assert inst["ok"] is True

        web_app = create_web_app(app)
        async with TestClient(TestServer(web_app)) as client:
            # 1. Operator is forbidden from setup endpoints
            r_op_ctx = await client.get(
                "/api/v1/setup/pack-context?pack_ids=elite_dangerous",
                cookies={SESSION_COOKIE: op_sess},
            )
            assert r_op_ctx.status == 403
            r_op_apply = await client.post(
                "/api/v1/setup/apply",
                json={"answers": {"cmdr_name": "Jameson"}},
                cookies={SESSION_COOKIE: op_sess},
            )
            assert r_op_apply.status == 403

            # 2. Admin fetches setup context for elite_dangerous
            r_ctx = await client.get(
                "/api/v1/setup/pack-context?pack_ids=elite_dangerous",
                cookies={SESSION_COOKIE: admin_sess},
            )
            assert r_ctx.status == 200
            ctx = await r_ctx.json()
            assert [p["pack_id"] for p in ctx["packs"]] == ["elite_dangerous"]
            field_keys = [f["key"] for f in ctx["setup_fields"]]
            assert "cmdr_name" in field_keys
            assert "rc_api_key" in field_keys
            assert "discord_webhook" in field_keys
            assert all(not f["already_configured"] for f in ctx["setup_fields"])
            recipe_ids = [r["recipe_id"] for r in ctx["recipes"]]
            assert "colonization_status" in recipe_ids
            assert len(ctx["companions"]) == 1
            assert ctx["companions"][0]["companion_id"] == "edmc_plugin"
            assert ctx["companions"][0]["ingest_ready"] is False

            # 3. Admin applies Quick Setup (credentials + starter recipe)
            secret_webhook = "https://discord.com/api/webhooks/123456/super-secret-hook"
            secret_rc_key = "rcc-secret-api-key-999"
            r_apply = await client.post(
                "/api/v1/setup/apply",
                json={
                    "pack_ids": ["elite_dangerous"],
                    "answers": {
                        "discord_webhook": secret_webhook,
                        "cmdr_name": "CMDR Jameson",
                        "rc_api_key": secret_rc_key,
                    },
                    "recipes": [
                        {
                            "pack_id": "elite_dangerous",
                            "recipe_id": "colonization_status",
                            "overwrite": False,
                        }
                    ],
                },
                cookies={SESSION_COOKIE: admin_sess},
            )
            assert r_apply.status == 200
            raw_text = await r_apply.text()
            # Never leak secrets in JSON response
            assert secret_webhook not in raw_text
            assert secret_rc_key not in raw_text

            res = await r_apply.json()
            assert res["ok"] is True
            assert set(res["env_keys_updated"]) >= {
                "DISCORD_WEBHOOK_URL",
                "ED_CMDR_NAME",
                "EDBRIDGE_INGEST_TOKEN",
                "RAVEN_COLONIAL_API_KEY",
            }
            assert res["destinations_updated"] == ["discord_main"]
            assert set(res["targets_updated"]) == {"my_edmc", "my_builds"}
            assert len(res["recipes_applied"]) == 1
            assert res["recipes_applied"][0]["recipe_id"] == "colonization_status"

            # Verify config.yaml uses ${ENV_VAR} placeholders (no plaintext secrets)
            cfg_yaml = (tmp_path / "config.yaml").read_text(encoding="utf-8")
            assert secret_webhook not in cfg_yaml
            assert secret_rc_key not in cfg_yaml
            assert "${DISCORD_WEBHOOK_URL}" in cfg_yaml
            assert "${EDBRIDGE_INGEST_TOKEN}" in cfg_yaml

            # Verify .env stores the actual secrets
            env_text = (tmp_path / ".env").read_text(encoding="utf-8")
            assert secret_webhook in env_text
            assert secret_rc_key in env_text

            # Verify live runtime state & refreshed context
            assert "discord_main" in app.config.destinations
            assert "my_edmc" in app.config.targets
            assert "my_builds" in app.config.targets
            assert "elite_dangerous_colonization_status" in app.config.templates
            assert app.config.plugins["raven_colonial"].settings.get("api_key") == secret_rc_key
            first_token = str(app.config.targets["my_edmc"].settings.get("ingest_token") or "")
            assert len(first_token) >= 16

            updated_ctx = res["context"]
            assert all(f["already_configured"] for f in updated_ctx["setup_fields"])
            assert updated_ctx["companions"][0]["ingest_ready"] is True
            col_rec = next(
                r for r in updated_ctx["recipes"] if r["recipe_id"] == "colonization_status"
            )
            assert col_rec["already_imported"] is True

            # 4. Companion config endpoint immediately embeds the generated ingest token
            r_comp = await client.post(
                "/api/v1/packs/elite_dangerous/companions/edmc_plugin/config",
                json={},
                cookies={SESSION_COOKIE: admin_sess},
            )
            assert r_comp.status == 200
            comp_res = await r_comp.json()
            assert comp_res["has_token"] is True
            assert first_token in comp_res["content"]

            # 5. Re-running setup preserves existing ingest token (no accidental rotation)
            # and skips already-imported recipe when overwrite=False
            r_apply2 = await client.post(
                "/api/v1/setup/apply",
                json={
                    "pack_ids": ["elite_dangerous"],
                    "answers": {"cmdr_name": "CMDR Updated"},
                    "recipes": [
                        {
                            "pack_id": "elite_dangerous",
                            "recipe_id": "colonization_status",
                            "overwrite": False,
                        }
                    ],
                },
                cookies={SESSION_COOKIE: admin_sess},
            )
            assert r_apply2.status == 200
            res2 = await r_apply2.json()
            assert res2["recipes_applied"] == []
            assert len(res2["recipes_skipped"]) == 1
            second_token = str(app.config.targets["my_edmc"].settings.get("ingest_token") or "")
            assert second_token == first_token
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_devops_post_install_setup_auto_binds_new_destination_to_recipe_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EDBRIDGE_INGEST_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)

    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    ebpack_bytes = _build_signed_ebpack(
        _DEVOPS_PACK_DIR, tmp_path, "devops_ops", priv_pem, "Platform Engineering"
    )

    app = await _boot_pure_core(tmp_path, auth_mode="local")
    try:
        await app.state.save_trusted_publisher(
            key_id=key_id, publisher="Platform Engineering", public_key_pem=pub_pem
        )
        inst = await app.install_ebpack(ebpack_bytes, overwrite=True)
        assert inst["ok"] is True

        web_app = create_web_app(app)
        async with TestClient(TestServer(web_app)) as client:
            r_apply = await client.post(
                "/api/v1/setup/apply",
                json={
                    "pack_ids": ["devops_ops"],
                    "answers": {
                        "discord_webhook": "https://discord.com/api/webhooks/99/ops-hook",
                        "service_health_url": "https://status.example.org/healthz",
                        "service_name": "billing-api",
                    },
                    "recipes": [
                        {
                            "pack_id": "devops_ops",
                            "recipe_id": "service_health_monitor",
                            "overwrite": False,
                        }
                    ],
                },
            )
            assert r_apply.status == 200
            res = await r_apply.json()
            assert res["effective_destination_id"] == "discord_main"
            assert "primary_service" in app.config.targets
            assert "ci_relay_main" in app.config.targets
            assert app.config.routes["service_health_check"].destinations == ["discord_main"]
            assert res["context"]["companions"][0]["ingest_ready"] is True

            # Companion config picks up ci_relay_main's ingest token
            r_comp = await client.post(
                "/api/v1/packs/devops_ops/companions/ci_relay_cli/config",
                json={},
            )
            assert r_comp.status == 200
            comp_res = await r_comp.json()
            assert comp_res["has_token"] is True
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_post_install_setup_validation_and_rollback(tmp_path: Path) -> None:
    app = await _boot_pure_core(tmp_path, auth_mode="local")
    try:
        before_yaml = (tmp_path / "config.yaml").read_text(encoding="utf-8")
        web_app = create_web_app(app)
        async with TestClient(TestServer(web_app)) as client:
            # Non-dict answers -> 400
            r1 = await client.post("/api/v1/setup/apply", json={"answers": "bad"})
            assert r1.status == 400

            # Unknown pack_id -> 404
            r2 = await client.post(
                "/api/v1/setup/apply",
                json={"pack_ids": ["nonexistent_pack"], "answers": {}},
            )
            assert r2.status == 404

            # Unknown explicit destination_id -> 400
            r3 = await client.post(
                "/api/v1/setup/apply",
                json={"answers": {}, "destination_id": "missing_dest"},
            )
            assert r3.status == 400

            # Unknown recipe -> 404, leaving config untouched
            r4 = await client.post(
                "/api/v1/setup/apply",
                json={
                    "answers": {"discord_webhook": "https://discord.com/api/webhooks/1/x"},
                    "recipes": [{"pack_id": "missing_pack", "recipe_id": "nope"}],
                },
            )
            assert r4.status == 404
            assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == before_yaml
            assert not (tmp_path / ".env").exists()
    finally:
        await app.shutdown()
