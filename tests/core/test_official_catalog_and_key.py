"""Tests for Stage 1: default official pack catalog URL and opt-in official Ed25519 key trust."""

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
    DEFAULT_OFFICIAL_PACK_CATALOG_URL,
    AppSettings,
    BridgeConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
)
from edbridge.core.security import (
    OFFICIAL_PUBLISHER_KEY_ID,
    OFFICIAL_PUBLISHER_NAME,
    OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM,
    compute_public_key_id,
    get_official_publisher_key_info,
)
from edbridge.core.state import StateStore
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_official_key_constant_matches_computed_fingerprint() -> None:
    computed = compute_public_key_id(OFFICIAL_PUBLISHER_PUBLIC_KEY_PEM)
    assert computed == OFFICIAL_PUBLISHER_KEY_ID
    untrusted = get_official_publisher_key_info()
    assert untrusted["publisher"] == OFFICIAL_PUBLISHER_NAME
    assert untrusted["key_id"] == OFFICIAL_PUBLISHER_KEY_ID
    assert untrusted["trusted"] is False
    trusted = get_official_publisher_key_info(trusted_key_ids={OFFICIAL_PUBLISHER_KEY_ID})
    assert trusted["trusted"] is True


def test_default_pack_catalog_urls_and_explicit_opt_out() -> None:
    default_app = AppSettings()
    assert default_app.pack_catalog_urls == [DEFAULT_OFFICIAL_PACK_CATALOG_URL]

    explicit_empty = AppSettings(pack_catalog_urls=[])
    assert explicit_empty.pack_catalog_urls == []

    # Copying config.example.yaml should inherit the default official catalog URL
    example_raw = yaml.safe_load((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    example_cfg = BridgeConfig.model_validate(example_raw)
    assert example_cfg.app.pack_catalog_urls == [DEFAULT_OFFICIAL_PACK_CATALOG_URL]


@pytest.mark.asyncio
async def test_zero_implicit_trust_on_fresh_state_store(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "fresh.db")
    await store.initialize()
    try:
        assert await store.list_trusted_publishers() == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_http_trust_official_key_rbac_idempotency_and_catalog_urls(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "edbridge.db"
    cfg = BridgeConfig(
        app=AppSettings(database_path=str(db_path)),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(
                enabled=True,
                auth_mode="remote",
                api_token="admin-secret-token",
            )
        ),
    )
    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    bridge = BridgeApp(cfg, config_path=cfg_path)
    await bridge.startup()
    try:
        # Create a non-admin member user to verify RBAC enforcement
        member = await bridge.auth.create_user("pilot", "PilotPass123!", Role.MEMBER)
        member_tok = await bridge.auth.create_session(member.user_id)

        web_app = create_web_app(bridge, api_token="admin-secret-token")
        admin_hdrs = {"Authorization": "Bearer admin-secret-token"}
        member_cookies = {SESSION_COOKIE: member_tok}

        async with TestClient(TestServer(web_app)) as client:
            # 1) Unauthenticated -> 401; non-admin -> 403
            r_unauth = await client.post("/api/v1/security/trust-official-key")
            assert r_unauth.status == 401
            r_member = await client.post(
                "/api/v1/security/trust-official-key", cookies=member_cookies
            )
            assert r_member.status == 403

            # 2) Fresh state has zero implicit trust & default official catalog URL
            r_sec = await client.get("/api/v1/security", headers=admin_hdrs)
            assert r_sec.status == 200
            sec_data = await r_sec.json()
            assert sec_data["pack_catalog_urls"] == [DEFAULT_OFFICIAL_PACK_CATALOG_URL]
            assert sec_data["official_publisher_key"]["key_id"] == OFFICIAL_PUBLISHER_KEY_ID
            assert sec_data["official_publisher_key"]["trusted"] is False

            r_packs = await client.get("/api/v1/packs", cookies=member_cookies)
            assert r_packs.status == 200
            packs_data = await r_packs.json()
            assert packs_data["pack_catalog_urls"] == [DEFAULT_OFFICIAL_PACK_CATALOG_URL]
            assert packs_data["official_publisher_key"]["trusted"] is False
            assert "public_key_pem" not in packs_data["official_publisher_key"]

            # 3) First admin click pins official key & reloads (201)
            r_trust_1 = await client.post(
                "/api/v1/security/trust-official-key", headers=admin_hdrs
            )
            assert r_trust_1.status == 201
            t1 = await r_trust_1.json()
            assert t1["ok"] is True
            assert t1["key_id"] == OFFICIAL_PUBLISHER_KEY_ID
            assert t1["already_trusted"] is False
            assert t1["reloaded"] is True

            # 4) Second click is idempotent (200, no redundant reload)
            r_trust_2 = await client.post(
                "/api/v1/security/trust-official-key", headers=admin_hdrs
            )
            assert r_trust_2.status == 200
            t2 = await r_trust_2.json()
            assert t2["already_trusted"] is True
            assert t2["reloaded"] is False

            # 5) Both /security and /packs now reflect trusted=True
            sec_after = await (await client.get("/api/v1/security", headers=admin_hdrs)).json()
            assert sec_after["official_publisher_key"]["trusted"] is True
            packs_after = await (await client.get("/api/v1/packs", headers=admin_hdrs)).json()
            assert packs_after["official_publisher_key"]["trusted"] is True

            # 6) Revoking official key flips trusted back to False
            r_del = await client.delete(
                f"/api/v1/security/trusted-keys/{OFFICIAL_PUBLISHER_KEY_ID}",
                headers=admin_hdrs,
            )
            assert r_del.status == 200
            sec_revoked = await (await client.get("/api/v1/security", headers=admin_hdrs)).json()
            assert sec_revoked["official_publisher_key"]["trusted"] is False

            # 7) PUT /api/v1/security validates & persists pack_catalog_urls
            r_bad_scheme = await client.put(
                "/api/v1/security",
                headers=admin_hdrs,
                json={"pack_catalog_urls": ["ftp://example.org/pack-index.json"]},
            )
            assert r_bad_scheme.status == 400

            r_bad_host = await client.put(
                "/api/v1/security",
                headers=admin_hdrs,
                json={"pack_catalog_urls": ["https://"]},
            )
            assert r_bad_host.status == 400

            r_dedup = await client.put(
                "/api/v1/security",
                headers=admin_hdrs,
                json={
                    "pack_catalog_urls": [
                        DEFAULT_OFFICIAL_PACK_CATALOG_URL,
                        "https://packs.example.org/index.json",
                        DEFAULT_OFFICIAL_PACK_CATALOG_URL,
                    ]
                },
            )
            assert r_dedup.status == 200
            assert bridge.config.app.pack_catalog_urls == [
                DEFAULT_OFFICIAL_PACK_CATALOG_URL,
                "https://packs.example.org/index.json",
            ]

            # Explicit empty list disables remote catalogs (air-gapped opt-out)
            r_clear = await client.put(
                "/api/v1/security",
                headers=admin_hdrs,
                json={"pack_catalog_urls": []},
            )
            assert r_clear.status == 200
            assert bridge.config.app.pack_catalog_urls == []
    finally:
        await bridge.shutdown()


def test_cli_trust_key_official_and_flag_exclusivity(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "cli.db"
    cfg_path.write_text(
        yaml.safe_dump({"app": {"database_path": str(db_path)}}),
        encoding="utf-8",
    )
    runner = CliRunner()

    # Mutually exclusive options rejected
    r_conflict = runner.invoke(
        cli, ["trust-key", "--official", "--list", "--config", str(cfg_path)]
    )
    assert r_conflict.exit_code != 0
    assert "Specify only one" in r_conflict.output

    # Pin official key via CLI
    r_ok = runner.invoke(cli, ["trust-key", "--official", "--config", str(cfg_path)])
    assert r_ok.exit_code == 0, r_ok.output
    data = json.loads(r_ok.output)
    assert data["ok"] is True
    assert data["official"] is True
    assert data["key_id"] == OFFICIAL_PUBLISHER_KEY_ID
    assert data["publisher"] == OFFICIAL_PUBLISHER_NAME

    # Verify --list shows the pinned official key
    r_list = runner.invoke(cli, ["trust-key", "--list", "--config", str(cfg_path)])
    assert r_list.exit_code == 0, r_list.output
    listed = json.loads(r_list.output)
    pubs = listed["trusted_publishers"] if isinstance(listed, dict) else listed
    assert any(p["key_id"] == OFFICIAL_PUBLISHER_KEY_ID for p in pubs)
