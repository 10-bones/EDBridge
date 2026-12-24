"""Tests for opt-in background Core + Pack update checks and Studio update routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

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
from edbridge.core.net import NetworkPolicyError
from edbridge.core.pack_catalog import PackIndexDocument, PackIndexEntry, sign_pack_index
from edbridge.core.packs import PACK_SIGNATURE_FILENAME, build_pack_archive, sign_pack_directory
from edbridge.core.security import generate_publisher_keypair
from edbridge.core.updates import (
    fetch_latest_core_release,
    is_update_check_due,
    reconcile_update_snapshot,
)
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE
from edbridge.plugins import get_core_plugins


def _make_pack(
    pack_dir: Path,
    *,
    pack_id: str,
    version: str,
    priv_pem: str,
    publisher: str = "Test Pub",
) -> Path:
    pid = f"{pack_id}_plug"
    plug_dir = pack_dir / "server" / "plugins" / pid
    plug_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "bridge-pack.yaml").write_text(
        f'api_version: "1.0"\n'
        f"pack:\n"
        f"  pack_id: {pack_id}\n"
        f'  name: "Pack {pack_id}"\n'
        f'  version: "{version}"\n'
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
    bundle = sign_pack_directory(pack_dir, priv_pem, publisher=publisher)
    (pack_dir / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return pack_dir


def test_update_check_config_defaults_and_validation() -> None:
    defaults = AppSettings()
    assert defaults.update_check_enabled is False
    assert defaults.update_check_interval_hours == 24
    assert defaults.core_release_check_url.startswith("https://")

    # Empty core_release_check_url disables core release lookup cleanly
    disabled_core = AppSettings(core_release_check_url="   ")
    assert disabled_core.core_release_check_url == ""

    with pytest.raises(ValueError, match="update_check_interval_hours"):
        AppSettings(update_check_interval_hours=0)
    with pytest.raises(ValueError, match="update_check_interval_hours"):
        AppSettings(update_check_interval_hours=169)
    with pytest.raises(ValueError, match="core_release_check_url"):
        AppSettings(core_release_check_url="javascript:alert(1)")


def test_update_check_due_and_reconcile() -> None:
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    assert is_update_check_due(None, interval_hours=24, now=now) is True
    recent = {"last_checked_at": (now - timedelta(hours=2)).isoformat()}
    assert is_update_check_due(recent, interval_hours=24, now=now) is False
    stale = {"last_checked_at": (now - timedelta(hours=25)).isoformat()}
    assert is_update_check_due(stale, interval_hours=24, now=now) is True

    # Reconciling clears core_update_available once current_version catches up
    snap = {
        "last_checked_at": recent["last_checked_at"],
        "source": "background",
        "core": {
            "latest_version": "3.1.0",
            "tag_name": "v3.1.0",
            "release_url": "https://github.com/10-bones/EDBridge/releases/tag/v3.1.0",
        },
        "packs": [],
        "warnings": [],
    }
    behind = reconcile_update_snapshot(
        snap,
        current_version="3.0.0",
        installed_packs={},
        enabled=True,
        interval_hours=24,
        core_release_check_url="https://example.org/release",
        pack_catalog_urls=[],
    )
    assert behind["core_update_available"] is True
    assert behind["total_updates_available"] == 1

    caught_up = reconcile_update_snapshot(
        snap,
        current_version="3.1.0",
        installed_packs={},
        enabled=True,
        interval_hours=24,
        core_release_check_url="https://example.org/release",
        pack_catalog_urls=[],
    )
    assert caught_up["core_update_available"] is False
    assert caught_up["total_updates_available"] == 0


async def test_fetch_latest_core_release_parsing_and_ssrf() -> None:
    payload: dict[str, object] = {
        "tag_name": "v9.2.0",
        "name": "ED-Bridge v9.2.0",
        "html_url": "https://github.com/10-bones/EDBridge/releases/tag/v9.2.0",
        "published_at": "2026-12-24T00:00:00Z",
        "prerelease": False,
        "draft": False,
    }

    async def _handle(_req: web.Request) -> web.Response:
        return web.json_response(payload)

    mock_app = web.Application()
    mock_app.router.add_get("/latest", _handle)

    async with TestServer(mock_app) as srv:
        url = str(srv.make_url("/latest"))

        # Strict SSRF policy blocks loopback release URL
        with pytest.raises(NetworkPolicyError):
            await fetch_latest_core_release(
                url,
                current_version="3.0.0",
                policy=OutboundNetworkPolicy(allow_private_networks=False),
            )

        # Allowed loopback parses GitHub Releases payload
        allow_lan = OutboundNetworkPolicy(allow_private_networks=True)
        info = await fetch_latest_core_release(url, current_version="3.0.0", policy=allow_lan)
        assert info["latest_version"] == "9.2.0"
        assert info["update_available"] is True
        assert info["release_url"].startswith("https://github.com/")

        # Prereleases do not trigger update_available
        payload["prerelease"] = True
        pre_info = await fetch_latest_core_release(url, current_version="3.0.0", policy=allow_lan)
        assert pre_info["update_available"] is False

        # Unsafe release URLs are stripped
        payload["prerelease"] = False
        payload["html_url"] = "javascript:alert(1)"
        sanitized = await fetch_latest_core_release(url, current_version="3.0.0", policy=allow_lan)
        assert sanitized["release_url"] == ""


async def test_opt_in_background_timer_disabled_by_default_and_toggled_via_security(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"app:\n"
        f"  name: upd-timer-test\n"
        f"  database_path: {(tmp_path / 'db.sqlite').as_posix()}\n"
        f"  packs_dir: {(tmp_path / 'packs').as_posix()}\n"
        f"  pack_catalog_urls: []\n"
        f"  core_release_check_url: ''\n"
        f"interfaces:\n"
        f"  http:\n"
        f"    auth_mode: local\n",
        encoding="utf-8",
    )
    from edbridge.core.config import load_config

    bridge = BridgeApp(
        load_config(cfg_path),
        plugins=get_core_plugins(),
        config_path=cfg_path,
        discover_entrypoints=False,
        discover_directory_packs=True,
    )
    await bridge.startup(start_sources=True, start_interfaces=False)
    try:
        # Opt-in OFF by default -> NO core.updates timer spawned
        owners = {t["owner_id"] for t in bridge.list_timers()}
        assert "core.updates" not in owners

        # Enable via HTTP security route -> spawns core.updates timer & persists
        web_app = create_web_app(bridge, api_token="test-tok")
        async with TestClient(TestServer(web_app)) as client:
            headers = {"Authorization": "Bearer test-tok"}
            r_put = await client.put(
                "/api/v1/security",
                headers=headers,
                json={
                    "update_check_enabled": True,
                    "update_check_interval_hours": 6,
                    "core_release_check_url": "",
                },
            )
            assert r_put.status == 200, await r_put.text()

            r_get = await client.get("/api/v1/security", headers=headers)
            assert r_get.status == 200
            sec = await r_get.json()
            assert sec["update_check_enabled"] is True
            assert sec["update_check_interval_hours"] == 6
            assert sec["core_release_check_url"] == ""

            owners_on = {t["owner_id"] for t in bridge.list_timers()}
            assert "core.updates" in owners_on

            # Disable again -> cancels core.updates timer
            r_off = await client.put(
                "/api/v1/security",
                headers=headers,
                json={"update_check_enabled": False},
            )
            assert r_off.status == 200
            owners_off = {t["owner_id"] for t in bridge.list_timers()}
            assert "core.updates" not in owners_off
    finally:
        await bridge.shutdown()


async def test_studio_updates_routes_cache_reconcile_and_rbac(tmp_path: Path) -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()

    # Build v1.0.0 (installed) and v2.0.0 (published in catalog)
    pack_v1_dir = _make_pack(
        tmp_path / "src_v1", pack_id="demo_upd", version="1.0.0", priv_pem=priv_pem
    )
    pack_v2_dir = _make_pack(
        tmp_path / "src_v2", pack_id="demo_upd", version="2.0.0", priv_pem=priv_pem
    )
    arc_v1, _ = build_pack_archive(pack_v1_dir, tmp_path / "demo_upd-1.0.0.ebpack")
    arc_v2, sha_v2 = build_pack_archive(pack_v2_dir, tmp_path / "demo_upd-2.0.0.ebpack")
    arc_v2_bytes = arc_v2.read_bytes()

    hits = {"core": 0, "catalog": 0}
    release_app = web.Application()

    async def _core_latest(_req: web.Request) -> web.Response:
        hits["core"] += 1
        return web.json_response(
            {
                "tag_name": "v9.9.0",
                "name": "ED-Bridge v9.9.0",
                "html_url": "https://github.com/10-bones/EDBridge/releases/tag/v9.9.0",
                "published_at": "2026-12-24T00:00:00Z",
                "prerelease": False,
                "draft": False,
            }
        )

    async def _catalog(req: web.Request) -> web.Response:
        hits["catalog"] += 1
        dl_url = str(req.url.with_path("/demo_upd-2.0.0.ebpack"))
        doc = sign_pack_index(
            PackIndexDocument(
                catalog_name="Mock Signed Catalog",
                packs=[
                    PackIndexEntry(
                        pack_id="demo_upd",
                        name="Pack demo_upd",
                        version="2.0.0",
                        download_url=dl_url,
                        sha256=sha_v2,
                        publisher="Test Pub",
                        key_id=key_id,
                    )
                ],
            ),
            priv_pem,
            publisher="Test Pub",
        )
        return web.Response(text=doc.model_dump_json(), content_type="application/json")

    async def _download_v2(_req: web.Request) -> web.Response:
        return web.Response(body=arc_v2_bytes, content_type="application/zip")

    release_app.router.add_get("/releases/latest", _core_latest)
    release_app.router.add_get("/pack-index.json", _catalog)
    release_app.router.add_get("/demo_upd-2.0.0.ebpack", _download_v2)

    async with TestServer(release_app) as remote_srv:
        core_url = str(remote_srv.make_url("/releases/latest"))
        cat_url = str(remote_srv.make_url("/pack-index.json"))

        cfg = BridgeConfig(
            app=AppSettings(
                name="upd-e2e",
                database_path=str(tmp_path / "state.db"),
                packs_dir=str(tmp_path / "packs"),
                pack_catalog_urls=[cat_url],
                core_release_check_url=core_url,
                update_check_enabled=False,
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
        try:
            await bridge.state.save_trusted_publisher(
                key_id=key_id, publisher="Test Pub", public_key_pem=pub_pem
            )
            await bridge.install_ebpack(arc_v1.read_bytes(), overwrite=True)

            admin = await bridge.auth.create_user("admin", "AdminPass123!", role=Role.ADMIN)
            member = await bridge.auth.create_user("member", "MemberPass123!", role=Role.MEMBER)
            admin_tok = await bridge.auth.create_session(admin.user_id)
            member_tok = await bridge.auth.create_session(member.user_id)

            web_app = create_web_app(bridge)
            async with TestClient(TestServer(web_app)) as client:
                # Member is forbidden
                r_m1 = await client.get(
                    "/api/v1/updates/status", cookies={SESSION_COOKIE: member_tok}
                )
                assert r_m1.status == 403
                r_m2 = await client.post(
                    "/api/v1/updates/check", cookies={SESSION_COOKIE: member_tok}
                )
                assert r_m2.status == 403

                # Initial admin status makes zero network calls
                r_init = await client.get(
                    "/api/v1/updates/status", cookies={SESSION_COOKIE: admin_tok}
                )
                assert r_init.status == 200
                init_data = await r_init.json()
                assert init_data["enabled"] is False
                assert init_data["last_checked_at"] is None
                assert init_data["total_updates_available"] == 0
                assert init_data["core"]["current_version"] == __version__
                assert hits == {"core": 0, "catalog": 0}

                # Manual check queries both Core + Catalog and caches results
                r_chk = await client.post(
                    "/api/v1/updates/check", cookies={SESSION_COOKIE: admin_tok}, json={}
                )
                assert r_chk.status == 200
                chk_data = await r_chk.json()
                assert chk_data["core_update_available"] is True
                assert chk_data["core"]["latest_version"] == "9.9.0"
                assert chk_data["pack_updates_available"] == 1
                assert chk_data["total_updates_available"] == 2
                assert chk_data["last_checked_at"] is not None
                assert hits == {"core": 1, "catalog": 1}

                # Subsequent GET /status serves cache without hitting network
                r_cached = await client.get(
                    "/api/v1/updates/status", cookies={SESSION_COOKIE: admin_tok}
                )
                assert r_cached.status == 200
                cached_data = await r_cached.json()
                assert cached_data["total_updates_available"] == 2
                assert hits == {"core": 1, "catalog": 1}

                # Installing v2.0.0 immediately reconciles pack_updates_available -> 0
                await bridge.install_ebpack(arc_v2_bytes, overwrite=True)
                r_after = await client.get(
                    "/api/v1/updates/status", cookies={SESSION_COOKIE: admin_tok}
                )
                after_data = await r_after.json()
                assert after_data["pack_updates_available"] == 0
                assert after_data["core_update_available"] is True
                assert after_data["total_updates_available"] == 1
                assert hits == {"core": 1, "catalog": 1}
        finally:
            await bridge.shutdown()
