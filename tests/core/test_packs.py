"""Tests for the published Bridge Pack format (v1.0), signing, companions, overrides, and tabs."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, parse_role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    TargetEntryConfig,
)
from edbridge.core.manifest import export_contract_json_schema
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_companion_archive,
    build_pack_archive,
    discover_directory_packs,
    discover_entrypoint_packs,
    hash_pack_directory,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.security import compute_public_key_id, generate_publisher_keypair
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELITE_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-elite" / "src" / "edbridge_elite" / "pack"
)


def test_pack_schema_export_and_cli_scaffold_sign_build_verify(tmp_path: Path) -> None:
    schema = export_contract_json_schema("pack")
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "https://edbridge.dev/schemas/bridge-pack/v1.0.json"
    assert "pack" in schema["properties"]
    assert "server" in schema["properties"]
    assert "data" in schema["properties"]
    assert "overrides" in schema["properties"]

    runner = CliRunner()
    r_new = runner.invoke(cli, ["new-pack", "sim_racing", "--out", str(tmp_path)])
    assert r_new.exit_code == 0, r_new.output
    pack_dir = tmp_path / "sim_racing"
    assert (pack_dir / "bridge-pack.yaml").is_file()

    # Unsigned verify passes non-strict, fails strict
    r_v1 = runner.invoke(cli, ["verify-pack", str(pack_dir)])
    assert r_v1.exit_code == 0, r_v1.output
    r_v_strict_fail = runner.invoke(cli, ["verify-pack", str(pack_dir), "--strict"])
    assert r_v_strict_fail.exit_code != 0

    # Sign with Ed25519 key, verify strictly, detect tampering
    priv_pem, pub_pem, _key_id = generate_publisher_keypair()
    priv_file = tmp_path / "pub.key.pem"
    pub_file = tmp_path / "pub.pub.pem"
    priv_file.write_text(priv_pem, encoding="utf-8")
    pub_file.write_text(pub_pem, encoding="utf-8")

    r_sign = runner.invoke(
        cli,
        ["sign-pack", str(pack_dir), "--key", str(priv_file), "--publisher", "SimRacing Org"],
    )
    assert r_sign.exit_code == 0, r_sign.output
    assert (pack_dir / PACK_SIGNATURE_FILENAME).is_file()

    r_v_strict = runner.invoke(
        cli, ["verify-pack", str(pack_dir), "--strict", "--pub-key", str(pub_file)]
    )
    assert r_v_strict.exit_code == 0, r_v_strict.output

    # Build portable .ebpack archive and confirm directory discovery extracts it cleanly
    ebpack_path = tmp_path / "dist" / "sim_racing-0.1.0.ebpack"
    r_build = runner.invoke(cli, ["build-pack", str(pack_dir), "--out", str(ebpack_path)])
    assert r_build.exit_code == 0, r_build.output
    assert ebpack_path.is_file()

    packs_drop = tmp_path / "packs_drop"
    packs_drop.mkdir()
    (packs_drop / ebpack_path.name).write_bytes(ebpack_path.read_bytes())
    discovered = discover_directory_packs(packs_drop)
    assert len(discovered) == 1
    assert (discovered[0] / "bridge-pack.yaml").is_file()

    # Tampering with a client companion file invalidates the pack Ed25519 signature!
    relay = pack_dir / "data" / "companions" / "sim_racing_client" / "relay.py"
    relay.write_text("# tampered\n", encoding="utf-8")
    r_tamper = runner.invoke(
        cli, ["verify-pack", str(pack_dir), "--strict", "--pub-key", str(pub_file)]
    )
    assert r_tamper.exit_code != 0
    assert "does not match Ed25519 signature" in r_tamper.output


def test_official_elite_dangerous_pack_verifies_and_companion_is_deterministic() -> None:
    assert _ELITE_PACK_DIR.is_dir()
    report = verify_pack_directory(_ELITE_PACK_DIR, strict=False)
    assert report.ok is True, report.errors
    assert report.pack_id == "elite_dangerous"
    assert set(report.plugins_checked) == {
        "elite_dangerous",
        "raven_colonial",
        "inara",
        "edsm",
    }
    assert len(report.companions_checked) == 1
    assert report.companions_checked[0]["companion_id"] == "edmc_plugin"
    assert report.companions_checked[0]["filename"] == "EDBridge.zip"

    # Companion ZIP archive is byte-for-byte deterministic across repeated builds
    from edbridge.core.packs import load_pack_manifest

    manifest = load_pack_manifest(_ELITE_PACK_DIR)
    comp = manifest.data.companions[0]
    raw1, name1, sha1 = build_companion_archive(_ELITE_PACK_DIR, comp)
    raw2, name2, sha2 = build_companion_archive(_ELITE_PACK_DIR, comp)
    assert name1 == name2 == "EDBridge.zip"
    assert sha1 == sha2
    assert raw1 == raw2
    with zipfile.ZipFile(io.BytesIO(raw1)) as zf:
        names = set(zf.namelist())
        assert "EDBridge/load.py" in names
        assert "EDBridge/edbridge_sender.py" in names
        assert "EDBridge/edbridge_spool.py" in names

    # If installed via pip -e packages/edbridge-elite, entry-point discovery finds it
    ep_packs = discover_entrypoint_packs()
    if ep_packs:
        assert _ELITE_PACK_DIR.resolve() in ep_packs


@pytest.mark.asyncio
async def test_pack_overrides_sandboxed_tab_and_companion_endpoints(tmp_path: Path) -> None:
    # 1. Neutral Core without packs returns generic defaults
    cfg_neutral = BridgeConfig(app=AppSettings(database_path=":memory:"))
    app_neutral = BridgeApp(cfg_neutral, plugins=[], discover_entrypoints=False)
    await app_neutral.startup(start_sources=False, start_interfaces=False)
    try:
        ui = app_neutral.get_studio_ui_catalog()
        assert ui["branding"]["app_title"] == "Bridge Studio"
        assert ui["vocabulary"]["group"] == "Workspace"
        assert ui["vocabulary"]["member"] == "Member"
    finally:
        await app_neutral.shutdown()

    # 2. Loading the official Elite Dangerous Pack layers ED overrides, while admin YAML still wins
    cfg_ed = BridgeConfig(
        app=AppSettings(
            database_path=":memory:",
            vocabulary={"group": "Task Force"},  # Admin override beats pack override!
        ),
        targets={
            "edmc_main": TargetEntryConfig(
                plugin="elite_dangerous.edmc",
                settings={"ingest_token": "tok-cmdr-999"},
            )
        },
    )
    app_ed = BridgeApp(
        cfg_ed,
        plugins=[],
        packs=[_ELITE_PACK_DIR],
        discover_entrypoints=False,
    )
    await app_ed.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app_ed, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            # Auth status & schemas carry merged branding/vocabulary + sandboxed Builds tab
            r_auth = await client.get("/api/v1/auth/status")
            assert r_auth.status == 200
            auth_data = await r_auth.json()
            assert auth_data["branding"]["app_title"] == "ED-Bridge"
            assert auth_data["vocabulary"]["member"] == "Commander"
            assert auth_data["vocabulary"]["group"] == "Task Force"  # admin override won

            r_schemas = await client.get("/api/v1/schemas")
            assert r_schemas.status == 200
            sdata = await r_schemas.json()
            tabs = sdata["studio_ui"]["tabs"]
            builds_tab = next(t for t in tabs if t["tab_id"] == "raven_colonial.builds")
            assert builds_tab["entry_url"] == (
                "/api/v1/packs/elite_dangerous/studio-assets/builds/index.html"
            )

            # Sandboxed tab asset has strict CSP sandbox + SAMEORIGIN framing headers
            r_tab = await client.get(builds_tab["entry_url"])
            assert r_tab.status == 200
            csp = r_tab.headers.get("Content-Security-Policy", "")
            assert "sandbox allow-scripts;" in csp
            assert "connect-src 'none';" in csp
            assert "frame-ancestors 'self';" in csp
            assert r_tab.headers.get("X-Frame-Options") == "SAMEORIGIN"

            # Path traversal on pack studio assets is blocked
            r_trav = await client.get(
                "/api/v1/packs/elite_dangerous/studio-assets/../../bridge-pack.yaml"
            )
            assert r_trav.status == 404

            # Immutable companion ZIP download returns deterministic SHA-256 headers
            r_dl = await client.get(
                "/api/v1/packs/elite_dangerous/companions/edmc_plugin/download"
            )
            assert r_dl.status == 200
            assert r_dl.headers.get("X-EDBridge-Companion-SHA256")
            assert r_dl.headers.get("X-EDBridge-Pack-SHA256") == hash_pack_directory(
                _ELITE_PACK_DIR
            )
            zip_bytes = await r_dl.read()
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                assert "EDBridge/load.py" in zf.namelist()
                assert "EDBridge/edbridge_config.json" not in zf.namelist()  # stays immutable!

            # Separate personal config endpoint renders member-scoped config JSON
            r_cfg = await client.post(
                "/api/v1/packs/elite_dangerous/companions/edmc_plugin/config",
                json={"member_handle": "CMDR Test"},
            )
            assert r_cfg.status == 200
            cdata = await r_cfg.json()
            assert cdata["filename"] == "edbridge_config.json"
            assert cdata["has_token"] is True
            parsed = json.loads(cdata["content"])
            assert parsed["ingest_token"] == "tok-cmdr-999"
            assert parsed["source"] == "elite_dangerous.edmc"
            assert parsed["cmdr_name"] == "CMDR Test"

            # Packs catalog endpoint lists loaded packs & artifact hosts
            r_packs = await client.get("/api/v1/packs")
            assert r_packs.status == 200
            pdata = await r_packs.json()
            assert pdata["packs"][0]["pack_id"] == "elite_dangerous"
            assert "inara.cz" in pdata["suggested_allowed_hosts"]["elite_dangerous"]
    finally:
        await app_ed.shutdown()


@pytest.mark.asyncio
async def test_strict_trust_mode_blocks_unsigned_directory_pack_and_allows_signed(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["new-pack", "trusted_demo", "--out", str(tmp_path / "packs")])
    assert res.exit_code == 0, res.output
    pack_dir = tmp_path / "packs" / "trusted_demo"

    # Unsigned directory pack is blocked in strict mode
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=":memory:",
            packs_dir=str(tmp_path / "packs"),
            plugin_trust_mode="strict",
        )
    )
    app1 = BridgeApp(cfg, plugins=[], discover_entrypoints=True)
    await app1.startup(start_sources=False, start_interfaces=False)
    try:
        assert "trusted_demo" not in app1.packs.packs
    finally:
        await app1.shutdown()

    # Sign the pack, pin publisher public key in SQLite, and confirm strict mode loads it
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    bundle = sign_pack_directory(pack_dir, priv_pem, publisher="Trusted Demo Org")
    (pack_dir / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    db_file = tmp_path / "strict.db"
    cfg_signed = BridgeConfig(
        app=AppSettings(
            database_path=str(db_file),
            packs_dir=str(tmp_path / "packs"),
            plugin_trust_mode="strict",
        )
    )
    app2 = BridgeApp(cfg_signed, plugins=[], discover_entrypoints=False)
    await app2.startup(start_sources=False, start_interfaces=False)
    await app2.state.save_trusted_publisher(
        key_id=key_id, publisher="Trusted Demo Org", public_key_pem=pub_pem
    )
    await app2.shutdown()

    app3 = BridgeApp(cfg_signed, plugins=[], discover_entrypoints=True)
    await app3.startup(start_sources=False, start_interfaces=False)
    try:
        assert "trusted_demo" in app3.packs.packs
        assert app3.packs.packs["trusted_demo"].signature_status == "publisher_signed"
        assert "trusted_demo" in app3.registry.plugins
        assert compute_public_key_id(pub_pem) == key_id
        # Also verify build_pack_archive works cleanly on signed pack
        arc, _sha = build_pack_archive(pack_dir, tmp_path / "trusted_demo.ebpack")
        assert arc.is_file()
    finally:
        await app3.shutdown()


def test_role_member_and_legacy_commander_alias_compatibility() -> None:
    assert parse_role("member") == Role.MEMBER
    assert parse_role("commander") == Role.COMMANDER
    assert parse_role("admin") == Role.ADMIN


@pytest.mark.asyncio
async def test_pack_reload_key_pinning_revocation_and_ebpack_clean_replace(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["new-pack", "reload_demo", "--out", str(tmp_path / "src_packs")])
    assert res.exit_code == 0, res.output
    src_pack = tmp_path / "src_packs" / "reload_demo"

    # 1. Verify .ebpack clean extraction removes stale files when archive updates
    extra_file = src_pack / "recipes" / "obsolete.yaml"
    extra_file.write_text("template:\n  name: Old\n  title: Old\n  body: Old\n", encoding="utf-8")
    packs_drop = tmp_path / "packs"
    packs_drop.mkdir()
    ebpack_dest = packs_drop / "reload_demo.ebpack"
    build_pack_archive(src_pack, ebpack_dest)
    d1 = discover_directory_packs(packs_drop)
    assert len(d1) == 1
    assert (d1[0] / "recipes" / "obsolete.yaml").is_file()

    # Remove obsolete file, sign, rebuild .ebpack -> stale file MUST disappear on re-extract
    extra_file.unlink()
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    bundle = sign_pack_directory(src_pack, priv_pem, publisher="Reload Demo Org")
    (src_pack / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    build_pack_archive(src_pack, ebpack_dest)
    d2 = discover_directory_packs(packs_drop)
    assert len(d2) == 1
    assert not (d2[0] / "recipes" / "obsolete.yaml").exists()

    # 2. Live reload honors newly pinned AND revoked Ed25519 publisher keys in strict mode
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=":memory:",
            packs_dir=str(packs_drop),
            plugin_trust_mode="strict",
        )
    )
    app = BridgeApp(cfg, plugins=[], discover_entrypoints=True)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Initially key is unpinned -> blocked in strict mode
        assert "reload_demo" not in app.packs.packs
        assert "reload_demo" not in app.registry.plugins

        # Pin key and hot-reload -> signed .ebpack now verifies & activates live!
        await app.state.save_trusted_publisher(
            key_id=key_id, publisher="Reload Demo Org", public_key_pem=pub_pem
        )
        await app.reload(app.config)
        assert "reload_demo" in app.packs.packs
        assert app.packs.packs["reload_demo"].signature_status == "publisher_signed"
        assert "reload_demo" in app.registry.plugins
        assert "reload_demo" in app._pack_verified_plugins

        # Revoke key and hot-reload -> pack & cached trust pin MUST be dropped immediately!
        await app.state.delete_trusted_publisher(key_id)
        await app.reload(app.config)
        assert "reload_demo" not in app.packs.packs
        assert "reload_demo" not in app.registry.plugins
        assert "reload_demo" not in app._pack_verified_plugins
    finally:
        await app.shutdown()
