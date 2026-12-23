"""Tests for Extensions packaging system, Target API Analyzer, and HttpJsonPlugin."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from edbridge_elite import get_plugins as get_elite_plugins

from edbridge.core.api_analyzer import analyze_target_url
from edbridge.core.app import BridgeApp
from edbridge.core.config import load_config
from edbridge.core.config_manager import ensure_default_config
from edbridge.core.extensions import ExtensionRegistry
from edbridge.core.targets import Target
from edbridge.extensions import get_builtin_extensions
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins


def test_elite_dangerous_extension_optional_toggles_and_dropin(tmp_path: Path) -> None:
    reg = ExtensionRegistry(get_builtin_extensions())
    # Drop-in custom YAML extension
    ext_dir = tmp_path / "extensions"
    ext_dir.mkdir()
    (ext_dir / "custom_game.yaml").write_text(
        "extension_id: custom_pack\n"
        "name: Custom Pack\n"
        "kind: workflow_pack\n"
        "default_plugins:\n"
        "  - plugin_id: http_json\n"
        "    enabled_by_default: true\n",
        encoding="utf-8",
    )
    assert reg.load_directory(ext_dir) == 1
    assert reg.get("custom_pack") is not None

    # Apply ED suite with Inara disabled, EDMC relay enabled
    updated, env, summary = reg.apply(
        "elite_dangerous_suite",
        {},
        plugin_enabled={
            "elite_dangerous": True,
            "raven_colonial": True,
            "inara": False,
            "edsm": True,
        },
        inputs={"cmdr_name": "Jameson", "rc_api_key": "rc-secret"},
        flags={"enable_edmc_relay": True},
        generated_tokens={"EDBRIDGE_INGEST_TOKEN": "tok-123"},
    )
    assert updated["plugins"]["elite_dangerous"]["enabled"] is True
    assert updated["plugins"]["inara"]["enabled"] is False
    assert "ed_edmc_relay" in updated["targets"]
    assert "ed_raven_builds" in updated["targets"]
    assert env["ED_CMDR_NAME"] == "Jameson"
    assert env["RAVEN_COLONIAL_API_KEY"] == "rc-secret"
    assert env["EDBRIDGE_INGEST_TOKEN"] == "tok-123"
    assert "ed_colonisation_card" in updated["templates"]
    assert "inara" not in updated["campaigns"]["ed_operations"]["enrichers"]
    assert "ed_session" in updated["campaigns"]["ed_operations"]["enrichers"]
    assert "ed_edmc_relay" in summary["added_targets"]


def test_server_pack_bundles_only_provided_destinations() -> None:
    reg = ExtensionRegistry(get_builtin_extensions())
    updated, env, summary = reg.apply(
        "gaming_servers_pack",
        {},
        inputs={
            "discord_announcements_url": "https://discord.com/api/webhooks/1/aaa",
            "discord_ops_url": "https://discord.com/api/webhooks/2/bbb",
        },
    )
    assert set(updated["destinations"].keys()) == {"discord_announcements", "discord_ops"}
    assert updated["destination_groups"]["discord_squad_hub"]["destinations"] == [
        "discord_announcements",
        "discord_ops",
    ]
    assert "DISCORD_ANNOUNCEMENTS_WEBHOOK" in env
    assert "discord_squad_hub" in summary["added_groups"]


async def test_api_analyzer_and_http_json_poller_end_to_end(tmp_path: Path) -> None:
    # Spin up a tiny mock REST API + OpenAPI spec
    api_app = web.Application()

    async def handle_status(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "service": "SquadCarrierAPI",
                "online": True,
                "carriers": [{"callsign": "X1Y-2Z3", "fuel": 850}],
            }
        )

    async def handle_openapi(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "openapi": "3.0.3",
                "info": {"title": "Squad Carrier API", "version": "1.2.0"},
                "paths": {
                    "/v1/status": {"get": {"summary": "Get carrier fleet status"}},
                    "/v1/dispatch": {"post": {"summary": "Schedule jump"}},
                },
            }
        )

    async def handle_rc_like(_: web.Request) -> web.Response:
        return web.json_response(
            {"buildId": "b-999", "buildName": "Coriolis Prime", "sumNeed": 4200}
        )

    api_app.router.add_get("/v1/status", handle_status)
    api_app.router.add_get("/openapi.json", handle_openapi)
    api_app.router.add_get("/api/project/b-999", handle_rc_like)

    async with TestServer(api_app) as mock_srv:
        base = str(mock_srv.make_url("")).rstrip("/")
        plugins = [*get_builtin_plugins(), *get_elite_plugins()]

        # 1. Analyze custom JSON endpoint (also discovers /openapi.json on same origin)
        report = await analyze_target_url(f"{base}/v1/status", plugins=plugins)
        assert report["reachable"] is True
        assert report["ok"] is True
        assert report["openapi"] is not None
        assert report["openapi"]["title"] == "Squad Carrier API"
        assert report["openapi"]["endpoint_count"] == 2
        field_paths = {f["path"] for f in report["json_fields"]}
        assert "data.service" in field_paths
        assert "data.carriers[].callsign" in field_paths
        assert any(s["type"] == "http_json.endpoint" for s in report["suggestions"])

        # 2. Analyze Raven Colonial-shaped payload -> plugin matcher recognizes it
        rc_report = await analyze_target_url(f"{base}/api/project/b-999", plugins=plugins)
        assert any(
            s["type"] == "raven_colonial.project"
            and s["suggested_settings"]["build_id"] == "b-999"
            for s in rc_report["suggestions"]
        )

        # 3. Full Studio HTTP API test: list extensions, apply extension, analyze & poll http_json
        cfg_path = tmp_path / "config.yaml"
        ensure_default_config(cfg_path, plugins=plugins)
        cfg = load_config(cfg_path)
        cfg.app.database_path = str(tmp_path / "ext.db")
        cfg.plugins["raven_colonial"].settings["poll_interval_seconds"] = 0

        bridge = BridgeApp(
            cfg,
            plugins=plugins,
            extensions=get_builtin_extensions(),
            config_path=cfg_path,
        )
        await bridge.startup(start_sources=False, start_interfaces=False)
        web_app = create_web_app(bridge, api_token="", ui_enabled=False)

        async with TestClient(TestServer(web_app)) as client:
            ext_res = await client.get("/api/v1/extensions")
            assert ext_res.status == 200
            ext_ids = {e["extension_id"] for e in (await ext_res.json())["extensions"]}
            expected = {
                "elite_dangerous_suite",
                "gaming_servers_pack",
                "personal_and_social_pack",
            }
            assert expected <= ext_ids

            apply_res = await client.post(
                "/api/v1/extensions/gaming_servers_pack/apply",
                json={
                    "inputs": {
                        "discord_announcements_url": "https://discord.com/api/webhooks/1/test"
                    }
                },
            )
            assert apply_res.status == 200
            apply_data: dict[str, Any] = await apply_res.json()
            assert "discord_squad_hub" in apply_data["summary"]["added_groups"]

            # Analyze through Studio HTTP endpoint
            an_res = await client.post(
                "/api/v1/targets/analyze", json={"url": f"{base}/v1/status"}
            )
            assert an_res.status == 200
            an_body = await an_res.json()
            assert an_body["reachable"] is True

            # Poll using HttpJsonPoller directly on a registered target
            t = Target(
                target_id="my_carriers",
                plugin="http_json.endpoint",
                settings={"url": f"{base}/v1/status", "event_type": "custom.carriers"},
            )
            bridge.targets.register(t)
            poller = bridge.registry.pollers["http_json.endpoint"]
            events = await poller.poll(t, force=False)
            assert len(events) == 1
            assert events[0].event_type == "custom.carriers"
            assert events[0].data["service"] == "SquadCarrierAPI"
            # Unchanged poll without force returns empty list
            assert await poller.poll(t, force=False) == []

        await bridge.shutdown()
