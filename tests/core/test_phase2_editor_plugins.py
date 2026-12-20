"""Phase 2 Pluggable UX Editor regression tests: StudioEditorSpec & sandboxed asset serving."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import AppSettings, BridgeConfig, HttpInterfaceConfig, InterfacesConfig
from edbridge.interfaces.http.server import create_web_app
from edbridge.interfaces.http.studio_routes import SESSION_COOKIE


def _load_temp_editor_plugin(tmp_path: Path):
    """Create a real plugin module on disk with a sibling studio_assets/ directory."""
    pkg_dir = tmp_path / "custom_editor_pkg"
    assets_dir = pkg_dir / "studio_assets"
    assets_dir.mkdir(parents=True)
    (assets_dir / "editor.html").write_text(
        "<!doctype html><html><body><script>"
        "window.parent.postMessage({jsonrpc:'2.0',method:'edbridge.editor.ready',params:{}},'*');"
        "</script></body></html>",
        encoding="utf-8",
    )
    # Secret outside studio_assets to verify path traversal protection
    (pkg_dir / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    mod_file = pkg_dir / "plugin.py"
    mod_file.write_text(
        """
from edbridge.sdk import (
    BridgePlugin,
    PluginContext,
    PluginManifest,
    PluginRegistry,
    PluginStudioConfig,
    StudioEditorSpec,
)

class CustomEditorPlugin(BridgePlugin):
    plugin_id = "custom_editor_test"

    def get_manifest(self) -> PluginManifest:
        return PluginManifest(
            plugin_id=self.plugin_id,
            name="Custom Editor Test Plugin",
            studio=PluginStudioConfig(
                editors=[
                    StudioEditorSpec(
                        editor_id="custom_editor_test.monaco",
                        label="Custom Code Editor",
                        description="Sandboxed test editor",
                        entry_asset="editor.html",
                    )
                ]
            ),
        )

    async def initialize(self, ctx: PluginContext) -> None:
        return None

    def register(self, registry: PluginRegistry) -> None:
        return None
""",
        encoding="utf-8",
    )

    spec = importlib.util.spec_from_file_location("custom_editor_test_mod", mod_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["custom_editor_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod.CustomEditorPlugin()


@pytest.mark.asyncio
async def test_studio_editor_manifest_and_sandboxed_asset_serving(tmp_path: Path) -> None:
    plugin = _load_temp_editor_plugin(tmp_path)
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        interfaces=InterfacesConfig(http=HttpInterfaceConfig(auth_mode="remote")),
    )
    app = BridgeApp(cfg, plugins=[plugin])
    await app.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app, api_token="")
    server = TestServer(web_app)
    client = TestClient(server)
    await client.start_server()
    try:
        admin = await app.auth.create_user("admin", "StrongPass!123", role=Role.ADMIN)
        tok = await app.auth.create_session(admin.user_id)

        # 1. Schemas catalog surfaces declared plugin editors with entry_url
        sc_resp = await client.get("/api/v1/schemas", cookies={SESSION_COOKIE: tok})
        assert sc_resp.status == 200
        sc = await sc_resp.json()
        editors = sc["studio_ui"]["editors"]
        assert len(editors) == 1
        assert editors[0]["editor_id"] == "custom_editor_test.monaco"
        assert (
            editors[0]["entry_url"]
            == "/api/v1/plugins/custom_editor_test/editor-assets/editor.html"
        )

        # 2. Unauthenticated request in remote mode is rejected (401)
        unauth = await client.get(editors[0]["entry_url"])
        assert unauth.status == 401

        # 3. Authenticated request returns HTML with strict sandbox CSP
        ok_resp = await client.get(editors[0]["entry_url"], cookies={SESSION_COOKIE: tok})
        assert ok_resp.status == 200
        assert "text/html" in ok_resp.headers.get("Content-Type", "")
        csp = ok_resp.headers.get("Content-Security-Policy", "")
        assert "connect-src 'none'" in csp
        assert "frame-ancestors 'self'" in csp
        assert ok_resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
        assert ok_resp.headers.get("X-Content-Type-Options") == "nosniff"
        body = await ok_resp.text()
        assert "edbridge.editor.ready" in body

        # 4. Path traversal outside studio_assets/ is strictly blocked
        trav = await client.get(
            "/api/v1/plugins/custom_editor_test/editor-assets/../secret.txt",
            cookies={SESSION_COOKIE: tok},
        )
        assert trav.status == 404
        assert app.resolve_plugin_editor_asset("custom_editor_test", "../secret.txt") is None
        assert app.resolve_plugin_editor_asset("custom_editor_test", "..\\secret.txt") is None
        assert app.resolve_plugin_editor_asset("unknown_plugin", "editor.html") is None
    finally:
        await client.close()
        await app.shutdown()
        sys.modules.pop("custom_editor_test_mod", None)
