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
