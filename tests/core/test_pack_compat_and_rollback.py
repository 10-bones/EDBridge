"""Tests for min_core_version compatibility enforcement and one-click directory pack rollback."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

from edbridge import __version__
from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    HttpInterfaceConfig,
    InterfacesConfig,
    OutboundNetworkPolicy,
)
from edbridge.core.pack_catalog import (
    PackIndexDocument,
    PackIndexEntry,
    is_core_version_compatible,
    sign_pack_index,
)
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    discover_directory_packs,
    inspect_ebpack_bytes,
    sign_pack_directory,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE
from edbridge.plugins import get_core_plugins


def _build_signed_pack_bytes(
    base_dir: Path,
    *,
    pack_id: str,
    version: str,
    min_core_version: str = "0.1.0",
    priv_pem: str,
) -> tuple[bytes, str]:
    src = base_dir / f"{pack_id}_{version.replace('.', '_')}"
    pid = f"{pack_id}_plug"
    plug_dir = src / "server" / "plugins" / pid
    plug_dir.mkdir(parents=True, exist_ok=True)
    (src / "bridge-pack.yaml").write_text(
        f'api_version: "1.0"\n'
        f"pack:\n"
        f"  pack_id: {pack_id}\n"
        f'  name: "Pack {pack_id}"\n'
        f'  version: "{version}"\n'
        f'  min_core_version: "{min_core_version}"\n'
        f'  description: "Test pack v{version}"\n'
        f'  author: "Tests"\n'
        f"server:\n"
        f"  plugins:\n"
        f"    - plugin_id: {pid}\n"
        f"      isolation: in_process\n"
        f'      spec: "server/plugins/{pid}/__init__.py:DemoPlugin"\n'
        f"      enabled_by_default: true\n",
        encoding="utf-8",
    )
    (plug_dir / "__init__.py").write_text(
        "from edbridge.sdk import (\n"
        "    BridgePlugin, PluginContext, PluginManifest, PluginProvides, PluginRegistry\n"
        ")\n\n"
        "class DemoPlugin(BridgePlugin):\n"
        f'    plugin_id = "{pid}"\n'
        f'    version = "{version}"\n'
        "    manifest = PluginManifest(\n"
        f'        plugin_id="{pid}", name="Demo {pid}", version="{version}",\n'
        '        description="Test plugin", provides=PluginProvides(),\n'
        "    )\n"
        "    async def initialize(self, ctx: PluginContext) -> None: self.ctx = ctx\n"
        "    def register(self, registry: PluginRegistry) -> None: pass\n",
        encoding="utf-8",
    )
    bundle = sign_pack_directory(src, priv_pem, publisher="Test Pub")
    (src / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    arc_path, sha = build_pack_archive(src, base_dir / f"{pack_id}-{version}.ebpack")
    return arc_path.read_bytes(), sha


def test_is_core_version_compatible_semver_cases() -> None:
    assert is_core_version_compatible("0.1.0", "3.1.0") is True
    assert is_core_version_compatible("3.1.0", "3.1.0") is True
    assert is_core_version_compatible("3.2.0", "3.1.0") is False
    assert is_core_version_compatible("99.0.0", "3.1.0") is False
    assert is_core_version_compatible("3.1.0-alpha.1", "3.1.0") is True
    assert is_core_version_compatible("3.1.0", "3.1.0-rc.1") is False
    assert is_core_version_compatible("", "3.1.0") is True


def test_inspect_ebpack_bytes_enforces_min_core_version(tmp_path: Path) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    arc_bytes, _ = _build_signed_pack_bytes(
        tmp_path,
        pack_id="future_pack",
        version="1.0.0",
        min_core_version="99.0.0",
        priv_pem=priv,
    )
    report = inspect_ebpack_bytes(
        arc_bytes,
        trusted_keys={key_id: pub},
        strict=True,
        core_version="3.1.0",
    )
    assert report["ok"] is False
    assert report["core_compatible"] is False
    assert report["min_core_version"] == "99.0.0"
    assert report["core_version"] == "3.1.0"
    assert any("requires Core >= 99.0.0" in e for e in report["errors"])

    ok_report = inspect_ebpack_bytes(
        arc_bytes,
        trusted_keys={key_id: pub},
        strict=True,
        core_version="99.0.0",
    )
    assert ok_report["ok"] is True
    assert ok_report["core_compatible"] is True


@pytest.mark.asyncio
async def test_install_blocks_incompatible_and_rollback_restores_previous_version(
    tmp_path: Path,
) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    v1_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="alpha_pack",
        version="1.0.0",
        min_core_version="0.1.0",
        priv_pem=priv,
    )
    v2_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="alpha_pack",
        version="2.0.0",
        min_core_version="0.1.0",
        priv_pem=priv,
    )
    future_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="alpha_pack",
        version="3.0.0",
        min_core_version="99.0.0",
        priv_pem=priv,
    )

    packs_dir = tmp_path / "packs"
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="strict",
        ),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        admin = await bridge.auth.create_user("admin", "StrongPass123!", role=Role.ADMIN)
        member = await bridge.auth.create_user("member", "StrongPass123!", role=Role.MEMBER)
        admin_tok = await bridge.auth.create_session(admin.user_id)
        member_tok = await bridge.auth.create_session(member.user_id)

        # Incompatible min_core_version is blocked cleanly
        with pytest.raises(ValueError, match="requires Core >= 99.0.0"):
            await bridge.install_ebpack(future_bytes, overwrite=True)

        # Install v1.0.0 -> no rollback snapshot yet
        res1 = await bridge.install_ebpack(v1_bytes, overwrite=True)
        assert res1["version"] == "1.0.0"
        assert res1["rollback_saved"] is False
        assert bridge.get_pack_rollback_info("alpha_pack") is None

        # Upgrade to v2.0.0 -> v1.0.0 saved in packs/.rollback/alpha_pack.ebpack
        res2 = await bridge.install_ebpack(v2_bytes, overwrite=True)
        assert res2["version"] == "2.0.0"
        assert res2["rollback_saved"] is True
        assert res2["rollback_version"] == "1.0.0"

        # Dot-prefixed .rollback directory must never be discovered as a live pack
        discovered = discover_directory_packs(packs_dir)
        assert all(".rollback" not in p.parts for p in discovered)

        # Verify HTTP REST API exposes rollback metadata, enforces RBAC, and executes rollback
        web_app = create_web_app(bridge)
        async with TestClient(TestServer(web_app)) as client:
            # GET /api/v1/packs includes rollback_available & rollback_version
            r_list = await client.get("/api/v1/packs", cookies={SESSION_COOKIE: admin_tok})
            assert r_list.status == 200
            packs_payload = (await r_list.json())["packs"]
            alpha = next(p for p in packs_payload if p["pack_id"] == "alpha_pack")
            assert alpha["version"] == "2.0.0"
            assert alpha["rollback_available"] is True
            assert alpha["rollback_version"] == "1.0.0"

            # Member cannot trigger rollback
            r_forb = await client.post(
                "/api/v1/packs/alpha_pack/rollback", cookies={SESSION_COOKIE: member_tok}
            )
            assert r_forb.status == 403

            # Admin rolls back from v2.0.0 -> v1.0.0
            r_rb = await client.post(
                "/api/v1/packs/alpha_pack/rollback", cookies={SESSION_COOKIE: admin_tok}
            )
            assert r_rb.status == 200
            rb_data = await r_rb.json()
            assert rb_data["rolled_back_from"] == "2.0.0"
            assert rb_data["rolled_back_to"] == "1.0.0"
            assert bridge.packs.get("alpha_pack").manifest.pack.version == "1.0.0"

            # Swapped v2.0.0 is now saved as rollback snapshot (undo rollback!)
            rb_info = bridge.get_pack_rollback_info("alpha_pack")
            assert rb_info is not None
            assert rb_info["version"] == "2.0.0"

            # Uninstall cleans up rollback files too
            r_del = await client.delete(
                "/api/v1/packs/alpha_pack", cookies={SESSION_COOKIE: admin_tok}
            )
            assert r_del.status == 200
            assert bridge.get_pack_rollback_info("alpha_pack") is None
            assert not (packs_dir / ".rollback" / "alpha_pack.ebpack").exists()

            # Rollback on unknown pack returns 404
            r_404 = await client.post(
                "/api/v1/packs/alpha_pack/rollback", cookies={SESSION_COOKIE: admin_tok}
            )
            assert r_404.status == 404
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_catalog_and_update_check_flag_incompatible_min_core_version(
    tmp_path: Path,
) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    v1_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="gamma_pack",
        version="1.0.0",
        min_core_version="0.1.0",
        priv_pem=priv,
    )
    future_bytes, future_sha = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="gamma_pack",
        version="2.0.0",
        min_core_version="99.0.0",
        priv_pem=priv,
    )

    # Serve catalog via local aiohttp TestServer (explicitly whitelisted for test)
    catalog_holder: dict[str, str] = {}

    async def handle_index(_request: web.Request) -> web.Response:
        return web.Response(text=catalog_holder["json"], content_type="application/json")

    remote_app = web.Application()
    remote_app.router.add_get("/pack-index.json", handle_index)

    async with TestClient(TestServer(remote_app)) as remote_client:
        base_url = str(remote_client.make_url("/")).rstrip("/")
        doc = PackIndexDocument(
            catalog_name="Compat Test Catalog",
            packs=[
                PackIndexEntry(
                    pack_id="gamma_pack",
                    name="Gamma Pack",
                    version="2.0.0",
                    min_core_version="99.0.0",
                    download_url=f"{base_url}/gamma_pack-2.0.0.ebpack",
                    sha256=future_sha,
                    publisher="Test Pub",
                    key_id=key_id,
                )
            ],
        )
        signed_doc = sign_pack_index(doc, priv, publisher="Test Pub")
        catalog_holder["json"] = signed_doc.model_dump_json()

        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "state.db"),
                packs_dir=str(tmp_path / "packs"),
                plugin_trust_mode="strict",
                pack_catalog_urls=[f"{base_url}/pack-index.json"],
                network=OutboundNetworkPolicy(allow_private_networks=True),
            )
        )
        bridge = BridgeApp(
            cfg,
            plugins=get_core_plugins(),
            discover_entrypoints=False,
            discover_directory_packs=True,
        )
        await bridge.startup(start_sources=False, start_interfaces=False)
        try:
            await bridge.state.save_trusted_publisher(
                key_id=key_id, publisher="Test Pub", public_key_pem=pub
            )
            await bridge.install_ebpack(v1_bytes, overwrite=True)

            cat = await bridge.fetch_pack_catalog(f"{base_url}/pack-index.json")
            assert cat["core_version"] == __version__
            entry = cat["packs"][0]
            assert entry["core_compatible"] is False
            assert "99.0.0" in entry["core_compatibility_error"]
            assert entry["update_available"] is True

            upd = await bridge.check_pack_updates()
            item = upd["updates"][0]
            assert item["update_available"] is True
            assert item["min_core_version"] == "99.0.0"
            assert item["core_compatible"] is False
            assert item["can_auto_update"] is False

            # Cached reconciled update status preserves core_compatible=False
            status = await bridge.get_update_status()
            s_item = status["packs"][0]
            assert s_item["core_compatible"] is False
            assert s_item["can_auto_update"] is False
        finally:
            await bridge.shutdown()


def test_cli_rollback_pack_command(tmp_path: Path) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    v1_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="cli_pack", version="1.0.0", priv_pem=priv
    )
    v2_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="cli_pack", version="2.0.0", priv_pem=priv
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"app:\n"
        f"  database_path: {(tmp_path / 'state.db').as_posix()}\n"
        f"  packs_dir: {(tmp_path / 'packs').as_posix()}\n"
        f"  plugin_trust_mode: warn\n",
        encoding="utf-8",
    )

    from edbridge.core.config import load_config

    async def _seed_versions() -> None:
        bridge = BridgeApp(
            load_config(cfg_path),
            config_path=cfg_path,
            plugins=get_core_plugins(),
            discover_entrypoints=False,
            discover_directory_packs=True,
        )
        await bridge.startup(start_sources=False, start_interfaces=False)
        try:
            await bridge.state.save_trusted_publisher(
                key_id=key_id, publisher="Test Pub", public_key_pem=pub
            )
            await bridge.install_ebpack(v1_bytes, overwrite=True)
            await bridge.install_ebpack(v2_bytes, overwrite=True)
        finally:
            await bridge.shutdown()

    asyncio.run(_seed_versions())

    runner = CliRunner()
    res = runner.invoke(cli, ["rollback-pack", "cli_pack", "--config", str(cfg_path)])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["rolled_back_from"] == "2.0.0"
    assert data["rolled_back_to"] == "1.0.0"


def test_semver_prerelease_numeric_pep440_and_malformed_fail_closed() -> None:
    from pydantic import ValidationError

    from edbridge.core.pack_catalog import PackIndexEntry, is_valid_semver

    # Numeric SemVer prerelease identifiers compare numerically (rc.2 < rc.10)
    assert is_core_version_compatible("3.1.0-rc.10", "3.1.0-rc.2") is False
    assert is_core_version_compatible("3.1.0-rc.2", "3.1.0-rc.10") is True
    # PEP-440 pre-release forms parse cleanly with proper stage precedence (dev < a < b < rc)
    assert is_core_version_compatible("3.1.0", "3.2.0rc1") is True
    assert is_core_version_compatible("3.2.0", "3.2.0rc1") is False
    assert is_core_version_compatible("3.1.0", "3.2.0.dev0") is True
    assert is_core_version_compatible("3.2.0.dev0", "3.2.0rc1") is True
    assert is_core_version_compatible("3.2.0b1", "3.2.0.dev1") is False
    assert is_core_version_compatible("3.2.0a1", "3.2.0.dev1") is False
    assert is_core_version_compatible("3.2.0a1", "3.2.0b1") is True
    # Case-sensitive ASCII ordering preserved for ordinary SemVer prerelease identifiers
    assert is_core_version_compatible("1.0.0-alpha", "1.0.0-BETA") is False
    assert is_core_version_compatible("1.0.0-BETA", "1.0.0-alpha") is True
    assert is_core_version_compatible("1.0.0-a", "1.0.0-alpha") is True
    assert is_core_version_compatible("1.0.0-alpha", "1.0.0-a") is False
    # Mixed SemVer min_core_version vs PEP-440 Core versions
    assert is_core_version_compatible("3.2.0-rc1", "3.2.0rc1") is True
    assert is_core_version_compatible("3.2.0-rc1", "3.2.0rc2") is True
    assert is_core_version_compatible("3.2.0-rc2", "3.2.0rc1") is False
    assert is_core_version_compatible("3.2.0-rc.1", "3.2.0rc1") is True
    assert is_core_version_compatible("3.2.0-dev.1", "3.2.0.dev1") is True
    assert is_core_version_compatible("3.2.0-dev.1", "3.2.0.dev2") is True
    assert is_core_version_compatible("3.2.0-dev.2", "3.2.0.dev1") is False
    assert is_core_version_compatible("3.2.0-dev.1", "3.2.0a1") is True
    assert is_core_version_compatible("3.2.0-alpha.1", "3.2.0a2") is True
    assert is_core_version_compatible("3.2.0-b1", "3.2.0b1") is True
    # Extended prerelease identifiers preserve ordering both in pure SemVer and mixed PEP-440
    from edbridge.core.pack_catalog import is_newer_version

    assert is_core_version_compatible("1.0.0-dev.2", "1.0.0-dev.1.test") is False
    assert is_newer_version("1.0.0-dev.1.test", "1.0.0-dev.2") is False
    assert is_newer_version("1.0.0-dev.2", "1.0.0-dev.1.test") is True
    assert is_core_version_compatible("3.2.0-dev.1.test", "3.2.0.dev2") is True
    assert is_core_version_compatible("3.2.0-dev.1.test", "3.2.0.dev1") is False
    assert is_core_version_compatible("3.2.0-rc1.test", "3.2.0rc2") is True
    assert is_core_version_compatible("3.2.0-rc1.test", "3.2.0rc1") is False
    # Catalog ranking (parse_semver_tuple) and is_newer_version share one total order
    from edbridge.core.pack_catalog import parse_semver_tuple

    assert parse_semver_tuple("1.0.0-rc2.test") < parse_semver_tuple("1.0.0-rc10.test")
    assert is_newer_version("1.0.0-rc10.test", "1.0.0-rc2.test") is True
    assert is_newer_version("1.0.0-rc2.test", "1.0.0-rc10.test") is False
    # Dotted a/b prereleases normalize consistently while bare -a < -alpha stays distinct
    assert is_core_version_compatible("3.2.0-b.10", "3.2.0b2") is False
    assert is_core_version_compatible("3.2.0-b.2", "3.2.0b10") is True
    assert is_core_version_compatible("3.2.0-a.10", "3.2.0a2") is False
    assert is_core_version_compatible("3.2.0-a.1", "3.2.0-alpha.1") is True
    assert is_core_version_compatible("1.0.0-a.1-hotfix", "1.0.0-a.1") is False
    assert is_core_version_compatible("3.2.0-a.1-hotfix", "3.2.0a2") is True
    assert is_newer_version("3.2.0-a.1-hotfix", "3.2.0a2") is False
    assert is_core_version_compatible("3.2.0-rc.1-hotfix", "3.2.0rc2") is True
    assert parse_semver_tuple("1.0.0-a.1") < parse_semver_tuple("1.0.0-a.1-hotfix")
    assert parse_semver_tuple("1.0.0-a.1-hotfix") < parse_semver_tuple("1.0.0-a.2")
    assert parse_semver_tuple("1.0.0-a.2") < parse_semver_tuple("1.0.0-a.foo")
    assert parse_semver_tuple("1.0.0-a.1-hotfix") != parse_semver_tuple("1.0.0-a.1.-hotfix")
    assert parse_semver_tuple("1.0.0-a") < parse_semver_tuple("1.0.0-alpha")
    # Suffixed stage counters stay distinct from dotted identifiers and compare counter first
    assert is_newer_version("1.0.0-rc1-hotfix", "1.0.0-rc2") is False
    assert is_newer_version("1.0.0-rc2", "1.0.0-rc1-hotfix") is True
    assert is_newer_version("1.0.0-rc1-hotfix", "1.0.0-rc1") is True
    assert is_newer_version("1.0.0-rc1.test", "1.0.0-rc1-hotfix") is False
    assert is_newer_version("1.0.0-rc1-hotfix", "1.0.0-rc1.test") is True
    assert parse_semver_tuple("1.0.0-rc1-hotfix") != parse_semver_tuple("1.0.0-rc1.-hotfix")
    assert (
        parse_semver_tuple("1.0.0-rc1")
        < parse_semver_tuple("1.0.0-rc1.-hotfix")
        < parse_semver_tuple("1.0.0-rc1.test")
        < parse_semver_tuple("1.0.0-rc1-hotfix")
        < parse_semver_tuple("1.0.0-rc1-hotfix.1")
        < parse_semver_tuple("1.0.0-rc2")
    )
    assert is_newer_version("1.0.0-dev1-hotfix", "1.0.0-dev2") is False
    assert is_core_version_compatible("3.2.0-rc2", "3.2.0-rc1-hotfix") is False
    # Malformed empty prerelease identifiers fail closed
    for malformed in ("3.2.0-dev..2", "3.2.0-rc1.", "3.2.0-.rc1", "3.2.0-.."):
        assert is_valid_semver(malformed) is False
        assert is_core_version_compatible(malformed, "3.2.0a1") is False
        assert is_core_version_compatible(malformed, "3.2.0rc1") is False
    # Oversized numeric counters fail closed without raising ValueError
    huge = "1.0.0-rc" + ("9" * 4301)
    assert is_valid_semver(huge) is False
    assert is_core_version_compatible(huge, "3.2.0") is False
    assert is_core_version_compatible("3.2.0", huge) is False
    # Malformed constraints fail CLOSED instead of open
    assert is_valid_semver(">=4.0.0") is False
    assert is_core_version_compatible(">=4.0.0", "3.1.0") is False
    assert is_core_version_compatible("not-a-version", "3.1.0") is False
    assert is_core_version_compatible("3.1.0", "not-a-version") is False

    with pytest.raises(ValidationError):
        PackIndexEntry(
            pack_id="bad_ver",
            name="Bad Ver",
            version="1.0.0",
            min_core_version=">=4.0.0",
            download_url="https://example.org/bad.ebpack",
        )


def test_verify_pack_unchecked_core_compatible_is_none_and_cli_enforces_core(
    tmp_path: Path,
) -> None:
    from edbridge.core.packs import verify_pack_directory

    pack_dir = tmp_path / "future_pack"
    pack_dir.mkdir()
    (pack_dir / "bridge-pack.yaml").write_text(
        "api_version: '1.0'\n"
        "pack:\n"
        "  pack_id: future_pack\n"
        "  name: Future Pack\n"
        "  version: '1.0.0'\n"
        "  min_core_version: '99.0.0'\n",
        encoding="utf-8",
    )

    # Without core_version, compatibility is unchecked (None), never falsely True
    unchecked = verify_pack_directory(pack_dir)
    assert unchecked.ok is True
    assert unchecked.core_compatible is None

    # CLI verify-pack checks against running Core by default
    runner = CliRunner()
    res_fail = runner.invoke(cli, ["verify-pack", str(pack_dir)])
    assert res_fail.exit_code == 1
    parsed = json.loads(res_fail.output)
    assert parsed["core_compatible"] is False

    # Opt-out flag allows version-independent verification
    res_ok = runner.invoke(cli, ["verify-pack", str(pack_dir), "--ignore-core-version"])
    assert res_ok.exit_code == 0
    parsed_ok = json.loads(res_ok.output)
    assert parsed_ok["core_compatible"] is None


@pytest.mark.asyncio
async def test_runtime_discovery_blocks_incompatible_dropped_pack(tmp_path: Path) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    incompat_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src",
        pack_id="dropped_future",
        version="1.0.0",
        min_core_version="99.0.0",
        priv_pem=priv,
    )
    (packs_dir / "dropped_future-1.0.0.ebpack").write_bytes(incompat_bytes)

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        assert bridge.packs.get("dropped_future") is None
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_rollback_noncanonical_filename_hash_verification_and_metadata_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()

    v1_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="nc_pack", version="1.0.0", priv_pem=priv
    )
    v2_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="nc_pack", version="2.0.0", priv_pem=priv
    )
    v3_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="nc_pack", version="3.0.0", priv_pem=priv
    )

    # Drop v1 under a noncanonical versioned filename
    noncanon = packs_dir / "nc_pack-1.0.0.ebpack"
    noncanon.write_bytes(v1_bytes)

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        assert bridge.packs.get("nc_pack") is not None
        assert bridge.packs.get("nc_pack").manifest.pack.version == "1.0.0"

        # 1) Upgrading noncanonical drop-in captures rollback snapshot and cleans up old file
        res_v2 = await bridge.install_ebpack(v2_bytes, overwrite=True)
        assert res_v2["rollback_saved"] is True
        assert res_v2["rollback_version"] == "1.0.0"
        assert not noncanon.exists()

        rb_before = bridge.get_pack_rollback_info("nc_pack")
        assert rb_before is not None and rb_before["version"] == "1.0.0"

        # 2) Simulate metadata replacement failure on upgrade to v3:
        #    previous consistent v1 snapshot pair must stay intact (never mismatched with v2!)
        orig_replace = Path.replace

        def _fail_meta_replace(self_p: Path, target: Path) -> Path:
            if target.name == "nc_pack.json":
                raise OSError("simulated disk error replacing rollback metadata")
            return orig_replace(self_p, target)

        monkeypatch.setattr(Path, "replace", _fail_meta_replace)
        res_v3 = await bridge.install_ebpack(v3_bytes, overwrite=True)
        monkeypatch.undo()

        assert res_v3["version"] == "3.0.0"
        assert res_v3["rollback_saved"] is False
        assert res_v3["rollback_warning"]

        # Existing metadata still points cleanly to the verified v1 archive
        rb_after_fail = bridge.get_pack_rollback_info("nc_pack")
        assert rb_after_fail is not None
        assert rb_after_fail["version"] == "1.0.0"
        rb_res = await bridge.rollback_pack("nc_pack")
        assert rb_res["rolled_back_to"] == "1.0.0"

        # 3) Tampering with rollback archive bytes is rejected by SHA-256 check
        rb_info = bridge.get_pack_rollback_info("nc_pack")
        assert rb_info is not None
        rb_arc = packs_dir / ".rollback" / rb_info["archive_file"]
        rb_arc.write_bytes(rb_arc.read_bytes() + b"corrupted")
        assert bridge.get_pack_rollback_info("nc_pack") is None
        with pytest.raises(FileNotFoundError, match="No valid rollback snapshot"):
            await bridge.rollback_pack("nc_pack")
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_concurrent_rollback_and_uninstall_cannot_resurrect_pack(tmp_path: Path) -> None:
    priv, pub, key_id = generate_publisher_keypair()
    v1_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="race_pack", version="1.0.0", priv_pem=priv
    )
    v2_bytes, _ = _build_signed_pack_bytes(
        tmp_path / "src", pack_id="race_pack", version="2.0.0", priv_pem=priv
    )

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(tmp_path / "packs"),
            plugin_trust_mode="warn",
        )
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        await bridge.install_ebpack(v1_bytes, overwrite=True)
        await bridge.install_ebpack(v2_bytes, overwrite=True)

        # Launch uninstall first and rollback concurrently: both serialize on _reload_lock
        uninstall_task = asyncio.create_task(bridge.uninstall_pack("race_pack"))
        rollback_task = asyncio.create_task(bridge.rollback_pack("race_pack"))
        outcomes = await asyncio.gather(uninstall_task, rollback_task, return_exceptions=True)

        # If uninstall succeeded, pack must NOT remain active; rollback must have failed or
        # run strictly before uninstall removed the pack.
        assert isinstance(outcomes[0], dict) and outcomes[0].get("ok") is True
        assert bridge.packs.get("race_pack") is None
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_rollback_prefix_isolation_corrupt_gen_overwrite_and_active_source_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    priv, pub, key_id = generate_publisher_keypair()
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()

    # 1) Incompatible pack skipped at startup still blocks overwrite=False
    incompat = _build_signed_pack_bytes(
        tmp_path / "src_inc",
        pack_id="blocked_pack",
        version="2.0.0",
        min_core_version="99.0.0",
        priv_pem=priv,
    )[0]
    compat = _build_signed_pack_bytes(
        tmp_path / "src_ok",
        pack_id="blocked_pack",
        version="1.0.0",
        min_core_version="0.1.0",
        priv_pem=priv,
    )[0]
    (packs_dir / "blocked_pack.ebpack").write_bytes(incompat)

    # 2) Stale canonical demo.ebpack (v1) + active noncanonical demo_next.ebpack (v2)
    demo_v1 = _build_signed_pack_bytes(
        tmp_path / "src_d1", pack_id="demo", version="1.0.0", priv_pem=priv
    )[0]
    demo_v2 = _build_signed_pack_bytes(
        tmp_path / "src_d2", pack_id="demo", version="2.0.0", priv_pem=priv
    )[0]
    demo_v3 = _build_signed_pack_bytes(
        tmp_path / "src_d3", pack_id="demo", version="3.0.0", priv_pem=priv
    )[0]
    (packs_dir / "demo.ebpack").write_bytes(demo_v1)
    (packs_dir / "demo_next.ebpack").write_bytes(demo_v2)

    # 3) Sibling pack with legacy rollback file whose pack_id literally equals demo-<v2_sha16>
    #    must NEVER be overwritten or pruned by demo's generation snapshots.
    rb_dir = packs_dir / ".rollback"
    rb_dir.mkdir(parents=True, exist_ok=True)
    v2_sha16 = hashlib.sha256(demo_v2).hexdigest()[:16]
    legacy_sibling_id = f"demo-{v2_sha16}"
    legacy_sibling_bytes = _build_signed_pack_bytes(
        tmp_path / "src_sib", pack_id=legacy_sibling_id, version="1.0.0", priv_pem=priv
    )[0]
    legacy_sibling_sha = hashlib.sha256(legacy_sibling_bytes).hexdigest()
    legacy_sibling_arc = rb_dir / f"{legacy_sibling_id}.ebpack"
    legacy_sibling_arc.write_bytes(legacy_sibling_bytes)
    (rb_dir / f"{legacy_sibling_id}.json").write_text(
        json.dumps(
            {
                "pack_id": legacy_sibling_id,
                "version": "1.0.0",
                "saved_at": "2026-12-24T00:00:00Z",
                "archive_sha256": legacy_sibling_sha,
                "replaced_by_version": "1.1.0",
            }
        ),
        encoding="utf-8",
    )

    sibling_gen = rb_dir / f"demo-extra@{'a' * 16}.ebpack"
    sibling_gen.write_bytes(b"sibling-snapshot")

    # 4) Pre-seed a corrupted generation file at demo_v2's expected '@' generation path
    corrupt_gen = rb_dir / f"demo@{v2_sha16}.ebpack"
    corrupt_gen.write_bytes(b"corrupted-bytes")

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        # overwrite=False must fail even though blocked_pack was skipped at startup
        with pytest.raises(FileExistsError):
            await bridge.install_ebpack(compat, overwrite=False)

        # Both registered pack AND running plugin must match active v2 (demo_next.ebpack)
        assert bridge.packs.get("demo").manifest.pack.version == "2.0.0"
        assert bridge.registry.plugins["demo_plug"].version == "2.0.0"
        assert bridge.get_pack_rollback_info(legacy_sibling_id) is not None

        # Upgrading to v3 snapshots v2, replaces corrupted '@' generation file,
        # and preserves both sibling 'demo-extra@*' and legacy sibling 'demo-<sha16>'!
        res_v3 = await bridge.install_ebpack(demo_v3, overwrite=True)
        assert res_v3["rollback_saved"] is True
        assert res_v3["rollback_version"] == "2.0.0"
        assert bridge.registry.plugins["demo_plug"].version == "3.0.0"
        assert sibling_gen.is_file()
        assert bridge.get_pack_rollback_info(legacy_sibling_id) is not None
        assert legacy_sibling_arc.read_bytes() == legacy_sibling_bytes

        # Rollback restores v2 pack AND v2 running plugin
        rb = await bridge.rollback_pack("demo")
        assert rb["rolled_back_to"] == "2.0.0"
        assert bridge.registry.plugins["demo_plug"].version == "2.0.0"
        assert sibling_gen.is_file()
        assert bridge.get_pack_rollback_info(legacy_sibling_id) is not None

        # Directory-listing PermissionError on .rollback must not fail snapshot save or uninstall
        orig_iterdir = Path.iterdir

        def _deny_rollback_listing(self_p: Path):
            if self_p.resolve() == rb_dir.resolve():
                raise PermissionError("simulated .rollback listing denied")
            return orig_iterdir(self_p)

        monkeypatch.setattr(Path, "iterdir", _deny_rollback_listing)
        res_v3_again = await bridge.install_ebpack(demo_v3, overwrite=True)
        assert res_v3_again["rollback_saved"] is True
        assert bridge.get_pack_rollback_info("demo") is not None

        uninst = await bridge.uninstall_pack("demo")
        assert uninst["ok"] is True
        assert bridge.packs.get("demo") is None
        # Runtime reloaded cleanly despite .rollback listing failure
        assert bridge.registry.plugins
        monkeypatch.undo()
        assert bridge.get_pack_rollback_info(legacy_sibling_id) is not None
    finally:
        await bridge.shutdown()


@pytest.mark.asyncio
async def test_install_verifies_source_hash_discovery_order_rollback_ownership_and_reload_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    priv, pub, key_id = generate_publisher_keypair()

    def _make_custom_pack(
        out_dir: Path,
        *,
        pack_id: str,
        version: str,
        plugin_id: str | None = None,
        extra_note: str = "",
        start_marker: Path | None = None,
    ) -> bytes:
        src = out_dir / f"{pack_id}_{version.replace('.', '_')}_{extra_note or 'base'}"
        src.mkdir(parents=True, exist_ok=True)
        plug_yaml = ""
        if plugin_id:
            plug_dir = src / "server" / "plugins" / plugin_id
            plug_dir.mkdir(parents=True, exist_ok=True)
            plug_yaml = (
                "server:\n"
                "  plugins:\n"
                f"    - plugin_id: {plugin_id}\n"
                "      isolation: in_process\n"
                f'      spec: "server/plugins/{plugin_id}/__init__.py:CustomPlugin"\n'
                "      enabled_by_default: true\n"
            )
            start_body = (
                f"    async def start(self) -> None:\n"
                f"        from pathlib import Path\n"
                f"        Path({str(start_marker)!r}).write_text('started', encoding='utf-8')\n"
                if start_marker is not None
                else ""
            )
            (plug_dir / "__init__.py").write_text(
                "from edbridge.sdk import (\n"
                "    BridgePlugin, PluginContext, PluginManifest, PluginProvides, PluginRegistry\n"
                ")\n\n"
                "class CustomPlugin(BridgePlugin):\n"
                f'    plugin_id = "{plugin_id}"\n'
                f'    version = "{version}"\n'
                f'    owner_pack = "{pack_id}"\n'
                "    manifest = PluginManifest(\n"
                f'        plugin_id="{plugin_id}", name="Custom {plugin_id}",\n'
                f'        version="{version}", description="Test {extra_note}",\n'
                "        provides=PluginProvides(),\n"
                "    )\n"
                "    async def initialize(self, ctx: PluginContext) -> None: self.ctx = ctx\n"
                "    def register(self, registry: PluginRegistry) -> None: pass\n"
                f"{start_body}",
                encoding="utf-8",
            )
        (src / "bridge-pack.yaml").write_text(
            f'api_version: "1.0"\n'
            f"pack:\n"
            f"  pack_id: {pack_id}\n"
            f'  name: "Pack {pack_id}"\n'
            f'  version: "{version}"\n'
            f'  min_core_version: "0.1.0"\n'
            f'  description: "Pack {pack_id} {extra_note}"\n'
            f'  author: "Tests"\n'
            f"{plug_yaml}",
            encoding="utf-8",
        )
        bundle = sign_pack_directory(src, priv, publisher="Test Pub")
        (src / PACK_SIGNATURE_FILENAME).write_text(
            bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        arc_path, _ = build_pack_archive(src, out_dir / f"{pack_id}_{extra_note}.ebpack")
        return arc_path.read_bytes()

    # 1) Discovery order among winning packs: obsolete a_alpha_old (no plugins) must NOT
    #    pull c_alpha_new ahead of b_beta for shared_plug.
    order_dir = tmp_path / "order_packs"
    order_dir.mkdir()
    (order_dir / "a_alpha_old.ebpack").write_bytes(
        _make_custom_pack(
            tmp_path / "ord", pack_id="alpha", version="1.0.0", plugin_id=None, extra_note="a"
        )
    )
    (order_dir / "b_beta.ebpack").write_bytes(
        _make_custom_pack(
            tmp_path / "ord",
            pack_id="beta",
            version="1.0.0",
            plugin_id="shared_plug",
            extra_note="b",
        )
    )
    (order_dir / "c_alpha_new.ebpack").write_bytes(
        _make_custom_pack(
            tmp_path / "ord",
            pack_id="alpha",
            version="2.0.0",
            plugin_id="shared_plug",
            extra_note="c",
        )
    )
    bridge_order = BridgeApp(
        BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "order.db"),
                packs_dir=str(order_dir),
                plugin_trust_mode="warn",
            )
        ),
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge_order.startup(start_sources=False, start_interfaces=False)
    try:
        assert bridge_order.registry.plugins["shared_plug"].owner_pack == "beta"  # type: ignore[attr-defined]
    finally:
        await bridge_order.shutdown()

    # 2) Duplicate noncanonical archives shadowing same-version upload must fail BEFORE
    #    starting the shadowed archive's plugins and roll back cleanly.
    packs_dir = tmp_path / "packs"
    packs_dir.mkdir()
    shadowed_start_marker = tmp_path / "shadowed_started.txt"
    demo_old_v2 = _make_custom_pack(
        tmp_path / "dup",
        pack_id="demo",
        version="2.0.0",
        plugin_id="demo_plug",
        extra_note="stale",
        start_marker=shadowed_start_marker,
    )
    demo_z_v1 = _make_custom_pack(
        tmp_path / "dup", pack_id="demo", version="1.0.0", plugin_id="demo_plug", extra_note="z"
    )
    demo_upload_v2 = _make_custom_pack(
        tmp_path / "dup",
        pack_id="demo",
        version="2.0.0",
        plugin_id="demo_plug",
        extra_note="uploaded",
    )
    (packs_dir / "demo_old.ebpack").write_bytes(demo_old_v2)
    (packs_dir / "demo_z.ebpack").write_bytes(demo_z_v1)

    own_dir = tmp_path / "own"
    first_v1 = _make_custom_pack(own_dir, pack_id="first", version="1.0.0", extra_note="f1")
    first_v2 = _make_custom_pack(own_dir, pack_id="first", version="2.0.0", extra_note="f2")
    second_v1 = _make_custom_pack(own_dir, pack_id="second", version="1.0.0", extra_note="s1")
    second_v2 = _make_custom_pack(own_dir, pack_id="second", version="2.0.0", extra_note="s2")

    from edbridge.core.config import RouteEntryConfig, RouteFilterConfig, TargetEntryConfig

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "state.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        ),
        targets={"t1": TargetEntryConfig(plugin="generic.webhook")},
        routes={
            "r_ev": RouteEntryConfig(
                mode="event_driven",
                targets=["t1"],
                filters=RouteFilterConfig(event_types=["demo.ping"]),
                formatter="json_summary",
                destinations=[],
            )
        },
    )
    bridge = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=True, start_interfaces=False)
    try:
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Test Pub", public_key_pem=pub
        )
        # Uploading demo_upload_v2 is shadowed by demo_old.ebpack -> must fail & roll back
        # BEFORE demo_old's plugin is ever started!
        with pytest.raises(RuntimeError, match="did not activate from installed archive"):
            await bridge.install_ebpack(demo_upload_v2, overwrite=True)
        assert not shadowed_start_marker.exists()
        assert bridge.packs.get("demo").manifest.pack.version == "1.0.0"

        # 3) Corrupted first.json referencing second@<sha>.ebpack must never delete it
        await bridge.install_ebpack(first_v1, overwrite=True)
        await bridge.install_ebpack(second_v1, overwrite=True)
        await bridge.install_ebpack(second_v2, overwrite=True)
        second_rb = bridge.get_pack_rollback_info("second")
        assert second_rb is not None
        second_arc_name = second_rb["archive_file"]
        assert second_arc_name == f"second@{hashlib.sha256(second_v1).hexdigest()[:16]}.ebpack"

        rb_dir = packs_dir / ".rollback"
        (rb_dir / "first.json").write_text(
            json.dumps(
                {
                    "pack_id": "first",
                    "version": "1.0.0",
                    "saved_at": "2026-12-24T00:00:00Z",
                    "archive_file": second_arc_name,
                    "archive_sha256": second_rb["archive_sha256"],
                }
            ),
            encoding="utf-8",
        )
        # Saving a replacement snapshot for 'first' must NOT touch second's archive
        await bridge.install_ebpack(first_v2, overwrite=True)
        assert bridge.get_pack_rollback_info("second") is not None
        # Point first.json at second's archive again before uninstalling 'first'
        (rb_dir / "first.json").write_text(
            json.dumps(
                {
                    "pack_id": "first",
                    "version": "1.0.0",
                    "saved_at": "2026-12-24T00:00:00Z",
                    "archive_file": second_arc_name,
                    "archive_sha256": second_rb["archive_sha256"],
                }
            ),
            encoding="utf-8",
        )
        await bridge.uninstall_pack("first")
        assert bridge.get_pack_rollback_info("second") is not None

        # 4) Early failure inside _reload_unlocked (before replacing registry) must NOT
        #    call plugin.stop() a second time on already-stopped original plugins.
        import edbridge.core.app as app_mod

        third_v1 = _make_custom_pack(
            own_dir, pack_id="third", version="1.0.0", plugin_id="third_plug", extra_note="t1"
        )
        await bridge.install_ebpack(third_v1, overwrite=True)
        third_inst = bridge.registry.plugins["third_plug"]
        stop_count = 0
        orig_third_stop = third_inst.stop

        async def _counting_stop() -> None:
            nonlocal stop_count
            stop_count += 1
            await orig_third_stop()

        monkeypatch.setattr(third_inst, "stop", _counting_stop)
        orig_signer = app_mod.resolve_registry_signer
        signer_failed_once = False

        async def _flaky_signer(state):
            nonlocal signer_failed_once
            if not signer_failed_once:
                signer_failed_once = True
                raise RuntimeError("transient signer failure")
            return await orig_signer(state)

        monkeypatch.setattr(app_mod, "resolve_registry_signer", _flaky_signer)
        with pytest.raises(RuntimeError, match="transient signer failure"):
            await bridge.uninstall_pack("third")
        monkeypatch.undo()
        assert stop_count == 1

        # 5) Late failure inside _reload_unlocked during uninstall_pack must stop
        #    partially started components before recovery reload (no duplicate subscriptions).
        orig_refresh = bridge.refresh_outbox_counts
        failed_once = False

        async def _flaky_refresh() -> dict[str, int]:
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise RuntimeError("transient outbox refresh error")
            return await orig_refresh()

        monkeypatch.setattr(bridge, "refresh_outbox_counts", _flaky_refresh)
        with pytest.raises(RuntimeError, match="transient outbox refresh error"):
            await bridge.uninstall_pack("second")
        monkeypatch.undo()

        # Verify event-driven route has exactly ONE scheduler subscription, not two
        event_subs = [
            s
            for s in bridge.bus._subscriptions.values()
            if getattr(s, "owner_id", "") == "core.scheduler"
        ]
        assert len(event_subs) == 1
    finally:
        await bridge.shutdown()
