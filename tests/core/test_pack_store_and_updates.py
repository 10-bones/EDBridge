"""Tests for Pure Core launcher, catalog install-by-ID, onboarding, batch install & updates."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from click.testing import CliRunner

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
    is_newer_version,
    is_valid_pack_id,
    parse_semver_tuple,
    resolve_pack_in_catalogs,
    sign_pack_index,
)
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
)
from edbridge.core.security import (
    OFFICIAL_PUBLISHER_KEY_ID,
    generate_publisher_keypair,
)
from edbridge.interfaces.cli.main import cli
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE
from edbridge.plugins import get_core_plugins


def _make_pack_dir(
    pack_dir: Path,
    *,
    pack_id: str,
    version: str,
    plugin_id: str | None = None,
    tag_val: str = "ok",
    priv_pem: str = "",
    publisher: str = "Test Publisher",
) -> Path:
    pid = plugin_id or f"{pack_id}_plug"
    plug_dir = pack_dir / "server" / "plugins" / pid
    plug_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "bridge-pack.yaml").write_text(
        f'api_version: "1.0"\n'
        f"pack:\n"
        f"  pack_id: {pack_id}\n"
        f'  name: "Pack {pack_id}"\n'
        f'  version: "{version}"\n'
        f'  description: "Test pack {pack_id} v{version}"\n'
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
        "    BridgePlugin,\n"
        "    PluginContext,\n"
        "    PluginManifest,\n"
        "    PluginProvides,\n"
        "    PluginRegistry,\n"
        ")\n\n"
        "class DemoPlugin(BridgePlugin):\n"
        f'    plugin_id = "{pid}"\n'
        f'    version = "{version}"\n'
        "    manifest = PluginManifest(\n"
        f'        plugin_id="{pid}",\n'
        f'        name="Demo {pid}",\n'
        f'        version="{version}",\n'
        '        description="Test pack plugin.",\n'
        "        provides=PluginProvides(),\n"
        "    )\n"
        f'    tag_val = "{tag_val}"\n\n'
        "    async def initialize(self, ctx: PluginContext) -> None:\n"
        "        self.ctx = ctx\n\n"
        "    def register(self, registry: PluginRegistry) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )
    if priv_pem:
        bundle = sign_pack_directory(pack_dir, priv_pem, publisher=publisher)
        (pack_dir / PACK_SIGNATURE_FILENAME).write_text(
            bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
    return pack_dir


def test_semver_helpers_and_pack_id_validation() -> None:
    assert is_valid_pack_id("elite_dangerous")
    assert is_valid_pack_id("devops-ops.v2")
    assert not is_valid_pack_id("../escape")
    assert not is_valid_pack_id("UPPER")
    assert not is_valid_pack_id("bad.")

    assert parse_semver_tuple("1.2.3") > parse_semver_tuple("1.2.3-rc1")
    assert is_newer_version("0.3.0", "0.2.0") is True
    assert is_newer_version("v2.0.0", "1.9.9") is True
    assert is_newer_version("1.0.0", "1.0.0-beta.1") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("0.1.0", "0.2.0") is False


async def test_resolve_pack_in_catalogs_prefers_signed_and_highest_version(
    tmp_path: Path,
) -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()

    unsigned_doc = PackIndexDocument(
        catalog_name="Unsigned Community",
        packs=[
            PackIndexEntry(
                pack_id="alpha",
                name="Alpha",
                version="9.9.9",
                download_url="alpha-9.9.9.ebpack",
            )
        ],
    )
    signed_doc = sign_pack_index(
        PackIndexDocument(
            catalog_name="Official Signed",
            packs=[
                PackIndexEntry(
                    pack_id="alpha",
                    name="Alpha",
                    version="1.2.0",
                    download_url="alpha-1.2.0.ebpack",
                    key_id=key_id,
                )
            ],
        ),
        priv_pem,
        publisher="Official",
    )

    async def _h_unsigned(_r: web.Request) -> web.Response:
        return web.Response(text=unsigned_doc.model_dump_json(), content_type="application/json")

    async def _h_signed(_r: web.Request) -> web.Response:
        return web.Response(text=signed_doc.model_dump_json(), content_type="application/json")

    async def _h_missing(_r: web.Request) -> web.Response:
        return web.Response(status=404)

    cat_app = web.Application()
    cat_app.router.add_get("/unsigned/pack-index.json", _h_unsigned)
    cat_app.router.add_get("/signed/pack-index.json", _h_signed)
    cat_app.router.add_get("/missing/pack-index.json", _h_missing)

    policy = OutboundNetworkPolicy(allow_private_networks=True)
    async with TestServer(cat_app) as srv:
        u_unsigned = str(srv.make_url("/unsigned/pack-index.json"))
        u_signed = str(srv.make_url("/signed/pack-index.json"))
        u_missing = str(srv.make_url("/missing/pack-index.json"))

        # Signed catalog beats unsigned even when unsigned advertises higher version
        resolved = await resolve_pack_in_catalogs(
            "alpha",
            [u_missing, u_unsigned, u_signed],
            policy=policy,
            trusted_keys={key_id: pub_pem},
        )
        assert resolved["entry"]["version"] == "1.2.0"
        assert resolved["signature_status"] == "publisher_signed"
        assert len(resolved["warnings"]) == 1  # missing catalog recorded as warning

        with pytest.raises(LookupError):
            await resolve_pack_in_catalogs(
                "nonexistent",
                [u_signed],
                policy=policy,
                trusted_keys={key_id: pub_pem},
            )


async def test_legacy_unpacked_directory_upgrades_atomically_to_ebpack(tmp_path: Path) -> None:
    packs_dir = tmp_path / "packs"
    legacy_dir = packs_dir / "legacy_demo"
    _make_pack_dir(legacy_dir, pack_id="legacy_demo", version="1.0.0", tag_val="legacy-v1")

    v2_src = tmp_path / "v2_src"
    _make_pack_dir(v2_src, pack_id="legacy_demo", version="2.0.0", tag_val="ebpack-v2")
    arc_v2, _ = build_pack_archive(v2_src, tmp_path / "legacy_demo-2.0.0.ebpack")

    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "upgrade.db"),
            packs_dir=str(packs_dir),
            plugin_trust_mode="warn",
        )
    )
    app = BridgeApp(
        cfg,
        plugins=get_core_plugins(),
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        assert app.packs.get("legacy_demo") is not None
        assert app.packs.get("legacy_demo").manifest.pack.version == "1.0.0"  # type: ignore[union-attr]
        assert app.registry.plugins["legacy_demo_plug"].tag_val == "legacy-v1"  # type: ignore[attr-defined]

        # Upgrade unpacked legacy dir to .ebpack -> legacy dir removed, v2 active
        res = await app.install_ebpack(arc_v2.read_bytes(), overwrite=True)
        assert res["ok"] is True
        assert res["version"] == "2.0.0"
        assert not legacy_dir.exists()
        assert (packs_dir / "legacy_demo.ebpack").is_file()
        assert app.registry.plugins["legacy_demo_plug"].tag_val == "ebpack-v2"  # type: ignore[attr-defined]
    finally:
        await app.shutdown()


async def test_studio_onboarding_batch_install_and_update_endpoints(tmp_path: Path) -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()

    # Build v1.0.0 of two packs + v2.0.0 update of pack_a
    p_a_v1 = _make_pack_dir(
        tmp_path / "a_v1", pack_id="pack_a", version="1.0.0", tag_val="a1", priv_pem=priv_pem
    )
    p_a_v2 = _make_pack_dir(
        tmp_path / "a_v2", pack_id="pack_a", version="2.0.0", tag_val="a2", priv_pem=priv_pem
    )
    p_b_v1 = _make_pack_dir(
        tmp_path / "b_v1", pack_id="pack_b", version="1.0.0", tag_val="b1", priv_pem=priv_pem
    )

    arc_a1, sha_a1 = build_pack_archive(p_a_v1, tmp_path / "pack_a-1.0.0.ebpack")
    arc_a2, sha_a2 = build_pack_archive(p_a_v2, tmp_path / "pack_a-2.0.0.ebpack")
    arc_b1, sha_b1 = build_pack_archive(p_b_v1, tmp_path / "pack_b-1.0.0.ebpack")

    catalog_state = {"version_a": "1.0.0"}

    def _build_catalog() -> str:
        ver_a = catalog_state["version_a"]
        doc = sign_pack_index(
            PackIndexDocument(
                catalog_name="Mock Store",
                packs=[
                    PackIndexEntry(
                        pack_id="pack_a",
                        name="Pack A",
                        version=ver_a,
                        download_url=f"pack_a-{ver_a}.ebpack",
                        sha256=sha_a1 if ver_a == "1.0.0" else sha_a2,
                        key_id=key_id,
                    ),
                    PackIndexEntry(
                        pack_id="pack_b",
                        name="Pack B",
                        version="1.0.0",
                        download_url="pack_b-1.0.0.ebpack",
                        sha256=sha_b1,
                        key_id=key_id,
                    ),
                ],
            ),
            priv_pem,
            publisher="Test Publisher",
        )
        return doc.model_dump_json()

    async def _h_catalog(_r: web.Request) -> web.Response:
        return web.Response(text=_build_catalog(), content_type="application/json")

    async def _h_a1(_r: web.Request) -> web.Response:
        return web.Response(body=arc_a1.read_bytes())

    async def _h_a2(_r: web.Request) -> web.Response:
        return web.Response(body=arc_a2.read_bytes())

    async def _h_b1(_r: web.Request) -> web.Response:
        return web.Response(body=arc_b1.read_bytes())

    async def _h_broken(_r: web.Request) -> web.Response:
        return web.Response(status=500)

    mock_app = web.Application()
    mock_app.router.add_get("/pack-index.json", _h_catalog)
    mock_app.router.add_get("/pack_a-1.0.0.ebpack", _h_a1)
    mock_app.router.add_get("/pack_a-2.0.0.ebpack", _h_a2)
    mock_app.router.add_get("/pack_b-1.0.0.ebpack", _h_b1)
    mock_app.router.add_get("/broken.ebpack", _h_broken)

    async with TestServer(mock_app) as mock_srv:
        cat_url = str(mock_srv.make_url("/pack-index.json"))
        url_a1 = str(mock_srv.make_url("/pack_a-1.0.0.ebpack"))
        url_b1 = str(mock_srv.make_url("/pack_b-1.0.0.ebpack"))
        url_bad = str(mock_srv.make_url("/broken.ebpack"))

        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "studio.db"),
                packs_dir=str(tmp_path / "packs"),
                plugin_trust_mode="strict",
                pack_catalog_urls=[cat_url],
                network=OutboundNetworkPolicy(allow_private_networks=True),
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
        admin_u = await bridge.auth.create_user("admin", "password1234", role=Role.ADMIN)
        op_u = await bridge.auth.create_user("oper", "password1234", role=Role.OPERATOR)
        admin_tok = await bridge.auth.create_session(admin_u.user_id)
        op_tok = await bridge.auth.create_session(op_u.user_id)

        web_app = create_web_app(bridge, api_token="", ui_enabled=False)
        try:
            async with TestClient(TestServer(web_app)) as client:
                # 1. Unauthenticated / non-admin RBAC checks
                assert (await client.post("/api/v1/packs/onboarding/dismiss")).status == 401
                assert (
                    await client.post(
                        "/api/v1/packs/onboarding/dismiss", cookies={SESSION_COOKIE: op_tok}
                    )
                ).status == 403
                assert (
                    await client.post(
                        "/api/v1/packs/install-batch",
                        json={"items": [{"url": url_a1}]},
                        cookies={SESSION_COOKIE: op_tok},
                    )
                ).status == 403
                assert (
                    await client.post(
                        "/api/v1/packs/check-updates", cookies={SESSION_COOKIE: op_tok}
                    )
                ).status == 403

                # 2. Admin sees packs_onboarding_needed=True; Operator sees False
                st_admin = await (
                    await client.get("/api/v1/auth/status", cookies={SESSION_COOKIE: admin_tok})
                ).json()
                assert st_admin["packs_count"] == 0
                assert st_admin["packs_onboarding_needed"] is True
                assert st_admin["packs_onboarding_dismissed"] is False

                st_op = await (
                    await client.get("/api/v1/auth/status", cookies={SESSION_COOKIE: op_tok})
                ).json()
                assert st_op["packs_onboarding_needed"] is False

                # 3. Dismiss & re-open onboarding persists cleanly
                d_res = await (
                    await client.post(
                        "/api/v1/packs/onboarding/dismiss",
                        json={"dismissed": True},
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                assert d_res["packs_onboarding_dismissed"] is True
                assert d_res["packs_onboarding_needed"] is False

                r_res = await (
                    await client.post(
                        "/api/v1/packs/onboarding/dismiss",
                        json={"dismissed": False},
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                assert r_res["packs_onboarding_needed"] is True

                # 4. Zero implicit trust: batch install in strict mode fails before key is pinned
                strict_fail = await (
                    await client.post(
                        "/api/v1/packs/install-batch",
                        json={
                            "trust_official_key": False,
                            "items": [{"url": url_a1, "sha256": sha_a1, "pack_id": "pack_a"}],
                        },
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                assert strict_fail["ok"] is False
                assert strict_fail["installed_count"] == 0
                assert strict_fail["failed_count"] == 1
                assert len(bridge.packs.packs) == 0

                # 5. Pin our test publisher key + test explicit trust_official_key flag
                await bridge.state.save_trusted_publisher(
                    key_id=key_id, publisher="Test Publisher", public_key_pem=pub_pem
                )
                batch_res = await (
                    await client.post(
                        "/api/v1/packs/install-batch",
                        json={
                            "trust_official_key": True,
                            "items": [
                                {"url": url_a1, "sha256": sha_a1, "pack_id": "pack_a"},
                                {"url": url_bad, "pack_id": "broken"},
                                {"url": url_b1, "sha256": sha_b1, "pack_id": "pack_b"},
                            ],
                        },
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                assert batch_res["ok"] is False
                assert batch_res["installed_count"] == 2
                assert batch_res["failed_count"] == 1
                assert batch_res["trusted_official_key_added"] is True
                assert batch_res["packs_onboarding_needed"] is False
                trusted_official = await bridge.state.get_trusted_publisher(
                    OFFICIAL_PUBLISHER_KEY_ID
                )
                assert trusted_official is not None
                assert set(bridge.packs.packs.keys()) == {"pack_a", "pack_b"}

                # 6. Catalog & check-updates detect v2.0.0 update for pack_a
                catalog_state["version_a"] = "2.0.0"
                cat_resp = await (
                    await client.post(
                        "/api/v1/packs/catalog",
                        json={"url": cat_url},
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                by_id = {p["pack_id"]: p for p in cat_resp["packs"]}
                assert by_id["pack_a"]["update_available"] is True
                assert by_id["pack_a"]["installed_version"] == "1.0.0"
                assert by_id["pack_b"]["update_available"] is False

                upd_resp = await (
                    await client.post(
                        "/api/v1/packs/check-updates",
                        cookies={SESSION_COOKIE: admin_tok},
                    )
                ).json()
                assert upd_resp["ok"] is True
                assert upd_resp["updates_available"] == 1
                upd_a = next(u for u in upd_resp["updates"] if u["pack_id"] == "pack_a")
                assert upd_a["latest_version"] == "2.0.0"
                assert upd_a["can_auto_update"] is True
        finally:
            await bridge.shutdown()


async def test_cli_install_pack_by_id_and_update_packs(tmp_path: Path) -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()

    p_v1 = _make_pack_dir(
        tmp_path / "cli_v1", pack_id="cli_pack", version="1.0.0", priv_pem=priv_pem
    )
    p_v2 = _make_pack_dir(
        tmp_path / "cli_v2", pack_id="cli_pack", version="2.0.0", priv_pem=priv_pem
    )
    arc_v1, sha_v1 = build_pack_archive(p_v1, tmp_path / "cli_pack-1.0.0.ebpack")
    arc_v2, sha_v2 = build_pack_archive(p_v2, tmp_path / "cli_pack-2.0.0.ebpack")
    state = {"ver": "1.0.0"}

    def _cat_json() -> str:
        ver = state["ver"]
        doc = sign_pack_index(
            PackIndexDocument(
                catalog_name="CLI Mock Catalog",
                packs=[
                    PackIndexEntry(
                        pack_id="cli_pack",
                        name="CLI Pack",
                        version=ver,
                        download_url=f"cli_pack-{ver}.ebpack",
                        sha256=sha_v1 if ver == "1.0.0" else sha_v2,
                        key_id=key_id,
                    )
                ],
            ),
            priv_pem,
            publisher="CLI Pub",
        )
        return doc.model_dump_json()

    async def _h_cli_cat(_r: web.Request) -> web.Response:
        return web.Response(text=_cat_json(), content_type="application/json")

    async def _h_cli_v1(_r: web.Request) -> web.Response:
        return web.Response(body=arc_v1.read_bytes())

    async def _h_cli_v2(_r: web.Request) -> web.Response:
        return web.Response(body=arc_v2.read_bytes())

    mock_app = web.Application()
    mock_app.router.add_get("/pack-index.json", _h_cli_cat)
    mock_app.router.add_get("/cli_pack-1.0.0.ebpack", _h_cli_v1)
    mock_app.router.add_get("/cli_pack-2.0.0.ebpack", _h_cli_v2)

    async with TestServer(mock_app) as srv:
        cat_url = str(srv.make_url("/pack-index.json"))
        cfg_path = tmp_path / "config.yaml"
        db_path = tmp_path / "cli.db"
        packs_dir = tmp_path / "packs"
        cfg_path.write_text(
            "app:\n"
            f'  database_path: "{db_path.as_posix()}"\n'
            f'  packs_dir: "{packs_dir.as_posix()}"\n'
            '  plugin_trust_mode: "strict"\n'
            "  network:\n"
            "    allow_private_networks: true\n"
            "  pack_catalog_urls:\n"
            f'    - "{cat_url}"\n',
            encoding="utf-8",
        )

        # Pin our test publisher key in SQLite
        from edbridge.core.state import StateStore

        store = StateStore(str(db_path))
        await store.initialize()
        await store.save_trusted_publisher(
            key_id=key_id, publisher="CLI Pub", public_key_pem=pub_pem
        )
        await store.close()

        runner = CliRunner()
        # Run Click commands in worker thread so asyncio.run() does not collide with pytest loop
        import asyncio

        res_inst = await asyncio.to_thread(
            runner.invoke, cli, ["install-pack", "cli_pack", "--config", str(cfg_path)]
        )
        assert res_inst.exit_code == 0, res_inst.output
        data_inst = json.loads(res_inst.output)
        assert data_inst["ok"] is True
        assert data_inst["pack_id"] == "cli_pack"
        assert data_inst["version"] == "1.0.0"

        # Publish v2.0.0 in catalog -> --check sees update without applying
        state["ver"] = "2.0.0"
        res_chk = await asyncio.to_thread(
            runner.invoke, cli, ["update-packs", "--check", "--config", str(cfg_path)]
        )
        assert res_chk.exit_code == 0, res_chk.output
        data_chk = json.loads(res_chk.output)
        assert data_chk["updates_available"] == 1
        assert data_chk["applied"] == []

        # Apply update
        res_upd = await asyncio.to_thread(
            runner.invoke, cli, ["update-packs", "--config", str(cfg_path)]
        )
        assert res_upd.exit_code == 0, res_upd.output
        data_upd = json.loads(res_upd.output)
        assert data_upd["ok"] is True
        assert len(data_upd["applied"]) == 1
        assert data_upd["applied"][0]["from_version"] == "1.0.0"
        assert data_upd["applied"][0]["to_version"] == "2.0.0"

        # Clean up scratch artifacts inside tmp_path
        shutil.rmtree(packs_dir, ignore_errors=True)


async def test_install_pack_by_id_rejects_pack_id_substitution(tmp_path: Path) -> None:
    """Catalog entry claiming pack_id='wanted_pack' pointing at 'other_pack' must be rejected."""
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    other_dir = _make_pack_dir(
        tmp_path / "other_pack", pack_id="other_pack", version="1.0.0", priv_pem=priv_pem
    )
    other_arc, other_sha = build_pack_archive(other_dir, tmp_path / "other_pack.ebpack")

    cat_doc = sign_pack_index(
        PackIndexDocument(
            catalog_name="Substituted Catalog",
            packs=[
                PackIndexEntry(
                    pack_id="wanted_pack",
                    name="Wanted Pack",
                    version="1.0.0",
                    download_url="other_pack.ebpack",
                    sha256=other_sha,
                    key_id=key_id,
                )
            ],
        ),
        priv_pem,
        publisher="Test Pub",
    )

    async def _h_cat(_r: web.Request) -> web.Response:
        return web.Response(text=cat_doc.model_dump_json(), content_type="application/json")

    async def _h_arc(_r: web.Request) -> web.Response:
        return web.Response(body=other_arc.read_bytes())

    mock_app = web.Application()
    mock_app.router.add_get("/pack-index.json", _h_cat)
    mock_app.router.add_get("/other_pack.ebpack", _h_arc)

    async with TestServer(mock_app) as srv:
        cat_url = str(srv.make_url("/pack-index.json"))
        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "sub.db"),
                packs_dir=str(tmp_path / "packs"),
                plugin_trust_mode="strict",
                network=OutboundNetworkPolicy(allow_private_networks=True),
                pack_catalog_urls=[cat_url],
            ),
        )
        app = BridgeApp(cfg, plugins=get_core_plugins(), discover_directory_packs=True)
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            await app.state.save_trusted_publisher(
                key_id=key_id, publisher="Test Pub", public_key_pem=pub_pem
            )
            with pytest.raises(ValueError, match="Pack ID mismatch"):
                await app.install_pack_by_id("wanted_pack")
            assert app.packs.get("other_pack") is None
            assert app.packs.get("wanted_pack") is None
        finally:
            await app.shutdown()
