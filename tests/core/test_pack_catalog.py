"""Tests for signed Community Pack Catalog (pack-index.json) and SSRF-safe URL installation."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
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
    export_pack_index_json_schema,
    sign_pack_index,
    verify_pack_index_signature,
)
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.interfaces.http.server import create_web_app

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_sample_pack(tmp_path: Path, pack_id: str = "demo_catalog_pack") -> Path:
    pack_dir = tmp_path / pack_id
    (pack_dir / "server" / "plugins" / pack_id).mkdir(parents=True)
    (pack_dir / "bridge-pack.yaml").write_text(
        textwrap.dedent(
            f"""
            api_version: "1.0"
            pack:
              pack_id: {pack_id}
              name: "Demo Catalog Pack"
              version: "1.2.3"
              min_core_version: "0.1.0"
              description: "Sample pack hosted in a static catalog."
              author: "Catalog Test"
              license: "MIT"
              tags: ["demo", "catalog"]
            server:
              plugins:
                - plugin_id: {pack_id}
                  isolation: in_process
                  spec: "server/plugins/{pack_id}/plugin.py:DemoCatalogPlugin"
                  enabled_by_default: true
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    (pack_dir / "server" / "plugins" / pack_id / "plugin.py").write_text(
        textwrap.dedent(
            f'''
            from __future__ import annotations
            from edbridge.sdk import (
                InternalEvent, Permission, PluginManifest, PluginProvides,
                SimplePlugin, Target, poller,
            )

            class DemoCatalogPlugin(SimplePlugin):
                plugin_id = "{pack_id}"
                version = "1.2.3"
                default_permissions = (Permission.EVENT_PUBLISH,)
                manifest = PluginManifest(
                    plugin_id="{pack_id}",
                    name="Demo Catalog",
                    version="1.2.3",
                    required_permissions=[Permission.EVENT_PUBLISH],
                    provides=PluginProvides(pollers=["{pack_id}.poll"]),
                )

                @poller("{pack_id}.poll")
                async def poll_target(self, target: Target) -> list[InternalEvent]:
                    return []
            '''
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_pack_index_schema_matches_checked_in_file() -> None:
    schema_path = REPO_ROOT / "schemas" / "pack-index-v1.0.json"
    assert schema_path.is_file()
    checked_in = json.loads(schema_path.read_text(encoding="utf-8"))
    assert checked_in == export_pack_index_json_schema()


def test_pack_index_signature_verify_and_tamper_detection() -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    doc = PackIndexDocument(
        catalog_name="Community Index",
        maintainer="Maintainer",
        packs=[
            PackIndexEntry(
                pack_id="sample_pack",
                name="Sample Pack",
                version="1.0.0",
                download_url="sample_pack.ebpack",
                sha256="a" * 64,
                key_id=key_id,
            )
        ],
    )

    signed = sign_pack_index(doc, priv_pem, publisher="Maintainer")
    status, _ = verify_pack_index_signature(signed, trusted_keys={key_id: pub_pem})
    assert status == "publisher_signed"

    status_unpinned, _ = verify_pack_index_signature(signed, trusted_keys={})
    assert status_unpinned == "untrusted_key"

    tampered = signed.model_copy(update={"catalog_name": "Tampered Catalog"})
    status_tampered, _ = verify_pack_index_signature(tampered, trusted_keys={key_id: pub_pem})
    assert status_tampered == "tampered"

    with pytest.raises(ValueError, match="http:// or https://"):
        PackIndexEntry(
            pack_id="bad_link",
            name="Bad",
            version="1.0.0",
            homepage="javascript:alert(1)",
            download_url="ok.ebpack",
        )


async def test_studio_catalog_browse_inspect_and_install_from_url(tmp_path: Path) -> None:
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    pack_dir = _make_sample_pack(tmp_path)
    bundle = sign_pack_directory(pack_dir, priv_pem, publisher="Catalog Publisher")
    (pack_dir / PACK_SIGNATURE_FILENAME).write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    archive_path, archive_sha = build_pack_archive(pack_dir, tmp_path / "demo_catalog_pack.ebpack")
    archive_bytes = archive_path.read_bytes()

    # Static catalog server on loopback (simulating GitHub Pages / GitHub Releases)
    catalog_doc = sign_pack_index(
        PackIndexDocument(
            catalog_name="Local Test Catalog",
            maintainer="Catalog Publisher",
            public_key_url="publisher.pub",
            packs=[
                PackIndexEntry(
                    pack_id="demo_catalog_pack",
                    name="Demo Catalog Pack",
                    version="1.2.3",
                    description="Hosted in static pack-index.json",
                    author="Catalog Publisher",
                    tags=["demo"],
                    download_url="files/demo_catalog_pack.ebpack",
                    sha256=archive_sha,
                    publisher="Catalog Publisher",
                    key_id=key_id,
                    plugins=["demo_catalog_pack"],
                )
            ],
        ),
        priv_pem,
        publisher="Catalog Publisher",
    )

    async def _serve_index(_req: web.Request) -> web.Response:
        return web.Response(
            text=catalog_doc.model_dump_json(indent=2),
            content_type="application/json",
        )

    async def _serve_pack(_req: web.Request) -> web.Response:
        return web.Response(body=archive_bytes, content_type="application/octet-stream")

    static_app = web.Application()
    static_app.router.add_get("/pack-index.json", _serve_index)
    static_app.router.add_get("/files/demo_catalog_pack.ebpack", _serve_pack)

    # Start static catalog HTTP server
    catalog_server = TestServer(static_app)
    await catalog_server.start_server()
    try:
        catalog_url = str(catalog_server.make_url("/pack-index.json"))
        pack_url = str(catalog_server.make_url("/files/demo_catalog_pack.ebpack"))

        cfg = BridgeConfig(
            app=AppSettings(
                database_path=str(tmp_path / "state.db"),
                packs_dir=str(tmp_path / "installed_packs"),
                pack_catalog_urls=[catalog_url],
                plugin_trust_mode="strict",
                network=OutboundNetworkPolicy(allow_private_networks=True),
            ),
            interfaces=InterfacesConfig(
                http=HttpInterfaceConfig(api_token="admin-tok", auth_mode="local")
            ),
        )
        bridge = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
        await bridge.startup(start_sources=False, start_interfaces=False)
        # Pin the publisher Ed25519 key in SQLite trust store
        await bridge.state.save_trusted_publisher(
            key_id=key_id, publisher="Catalog Publisher", public_key_pem=pub_pem
        )

        http_app = create_web_app(bridge, api_token="admin-tok", ui_enabled=False)
        hdrs = {"Authorization": "Bearer admin-tok"}
        async with TestClient(TestServer(http_app)) as client:
            # 1. GET /api/v1/packs exposes configured pack_catalog_urls
            resp = await client.get("/api/v1/packs", headers=hdrs)
            assert resp.status == 200
            data = await resp.json()
            assert data["pack_catalog_urls"] == [catalog_url]

            # 2. Fetch and verify signed catalog
            resp = await client.post(
                "/api/v1/packs/catalog", json={"url": catalog_url}, headers=hdrs
            )
            assert resp.status == 200
            cat = await resp.json()
            assert cat["signature_status"] == "publisher_signed"
            assert len(cat["packs"]) == 1
            entry = cat["packs"][0]
            assert entry["download_url"] == pack_url
            assert entry["publisher_trusted"] is True
            assert entry["already_installed"] is False

            # 3. Inspect URL rejects bad SHA-256 checksum
            bad_sha = await client.post(
                "/api/v1/packs/inspect-url",
                json={"url": pack_url, "sha256": "0" * 64},
                headers=hdrs,
            )
            assert bad_sha.status == 400
            assert "checksum mismatch" in (await bad_sha.json())["error"].lower()

            # 4. Inspect URL succeeds with matching SHA-256 and strict Ed25519 trust
            insp = await client.post(
                "/api/v1/packs/inspect-url",
                json={"url": pack_url, "sha256": archive_sha},
                headers=hdrs,
            )
            assert insp.status == 200
            insp_data = await insp.json()
            assert insp_data["ok"] is True
            assert insp_data["signature_status"] == "publisher_signed"
            assert insp_data["archive_sha256"] == archive_sha

            # 5. Install from URL installs & hot-reloads pack
            inst = await client.post(
                "/api/v1/packs/install-url",
                json={"url": pack_url, "sha256": archive_sha, "overwrite": True},
                headers=hdrs,
            )
            assert inst.status == 200
            inst_data = await inst.json()
            assert inst_data["ok"] is True
            assert inst_data["pack_id"] == "demo_catalog_pack"
            assert inst_data["signature_status"] == "publisher_signed"
            assert bridge.packs.get("demo_catalog_pack") is not None

            # 6. Catalog now reports the pack as already_installed
            resp2 = await client.post(
                "/api/v1/packs/catalog", json={"url": catalog_url}, headers=hdrs
            )
            assert resp2.status == 200
            cat2 = await resp2.json()
            assert cat2["packs"][0]["already_installed"] is True
            assert cat2["packs"][0]["installed_version"] == "1.2.3"

        await bridge.shutdown()
    finally:
        await catalog_server.close()


async def test_catalog_and_url_install_enforce_ssrf_network_policy(tmp_path: Path) -> None:
    """Remote mode (allow_private_networks=False) must block loopback/private URLs with 403."""
    cfg = BridgeConfig(
        app=AppSettings(
            database_path=str(tmp_path / "ssrf.db"),
            packs_dir=str(tmp_path / "packs"),
            network=OutboundNetworkPolicy(allow_private_networks=False),
        ),
        interfaces=InterfacesConfig(
            http=HttpInterfaceConfig(api_token="admin-tok", auth_mode="local")
        ),
    )
    bridge = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    await bridge.startup(start_sources=False, start_interfaces=False)
    try:
        http_app = create_web_app(bridge, api_token="admin-tok", ui_enabled=False)
        hdrs = {"Authorization": "Bearer admin-tok"}
        async with TestClient(TestServer(http_app)) as client:
            for endpoint, payload in (
                ("/api/v1/packs/catalog", {"url": "http://127.0.0.1:9999/pack-index.json"}),
                ("/api/v1/packs/inspect-url", {"url": "http://169.254.169.254/latest.ebpack"}),
                ("/api/v1/packs/install-url", {"url": "http://10.0.0.1/internal.ebpack"}),
            ):
                resp = await client.post(endpoint, json=payload, headers=hdrs)
                assert resp.status == 403, (
                    f"Expected 403 SSRF block on {endpoint}, got {resp.status}"
                )
    finally:
        await bridge.shutdown()


def test_build_release_assets_generates_signed_pack_index(tmp_path: Path) -> None:
    import importlib.util

    script_path = REPO_ROOT / "scripts" / "build_release_assets.py"
    spec = importlib.util.spec_from_file_location("build_release_assets_idx", script_path)
    assert spec is not None and spec.loader is not None
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    out = tmp_path / "rel"
    res = mod.build_release_assets(
        out_dir=out,
        signing_key_pem=priv_pem,
        publisher="ED-Bridge Official",
        index_base_url="https://github.com/example/edbridge/releases/download/v2.1.0",
    )
    assert res["ok"] is True
    index_path = out / "pack-index.json"
    assert index_path.is_file()
    assert "pack-index.json" in res["checksums"]

    doc = PackIndexDocument.model_validate_json(index_path.read_text(encoding="utf-8"))
    status, _ = verify_pack_index_signature(doc, trusted_keys={key_id: pub_pem})
    assert status == "publisher_signed"
    assert len(doc.packs) == 3
    assert {entry.pack_id for entry in doc.packs} == {
        "elite_dangerous",
        "devops_ops",
        "matrix",
    }
    assert doc.public_key_url == (
        "https://github.com/example/edbridge/releases/download/v2.1.0/edbridge-official.pub"
    )
    for entry in doc.packs:
        assert entry.download_url.startswith(
            "https://github.com/example/edbridge/releases/download/v2.1.0/"
        )
        assert entry.key_id == key_id
        assert len(entry.sha256) == 64
