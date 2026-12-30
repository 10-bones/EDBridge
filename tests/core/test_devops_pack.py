"""End-to-end verification of pure Core plugins + reference non-gaming DevOps Bridge Pack."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from edbridge.core.app import BridgeApp
from edbridge.core.config import load_config
from edbridge.core.packs import (
    PACK_SIGNATURE_FILENAME,
    build_pack_archive,
    sign_pack_directory,
    verify_pack_directory,
)
from edbridge.core.security import generate_publisher_keypair
from edbridge.core.targets import Target
from edbridge.plugins import get_core_plugins

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEVOPS_PACK_DIR = (
    _REPO_ROOT / "packages" / "edbridge-devops" / "src" / "edbridge_devops" / "pack"
)


def test_core_plugins_are_strictly_domain_agnostic() -> None:
    core_ids = {p.plugin_id for p in get_core_plugins()}
    assert core_ids == {
        "discord",
        "gotify",
        "ntfy",
        "slack",
        "twilio_sms",
        "email_smtp",
        "generic_webhook",
        "http_json",
    }
    for forbidden in ("elite_dangerous", "raven_colonial", "inara", "edsm"):
        assert forbidden not in core_ids


@pytest.mark.asyncio
async def test_devops_reference_pack_install_overrides_poller_skill_and_recipe(
    tmp_path: Path,
) -> None:
    assert _DEVOPS_PACK_DIR.is_dir()
    report = verify_pack_directory(_DEVOPS_PACK_DIR, strict=False)
    assert report.ok is True, report.errors
    assert report.pack_id == "devops_ops"
    assert report.plugins_checked == ["devops_ops"]

    # Copy to temp dir, sign with Ed25519, and build portable .ebpack archive
    staged = tmp_path / "devops_src"
    shutil.copytree(_DEVOPS_PACK_DIR, staged)
    priv_pem, pub_pem, key_id = generate_publisher_keypair()
    sig_bundle = sign_pack_directory(staged, priv_pem, publisher="Platform Engineering")
    (staged / PACK_SIGNATURE_FILENAME).write_text(
        sig_bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    arc_path = tmp_path / "devops_ops.ebpack"
    build_pack_archive(staged, arc_path)

    # Boot a pure domain-agnostic Core BridgeApp in strict trust mode
    packs_dir = tmp_path / "packs"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "app": {
                    "database_path": str(tmp_path / "ops.db"),
                    "packs_dir": str(packs_dir),
                    "plugin_trust_mode": "strict",
                    "network": {"allow_private_networks": True},
                },
                "interfaces": {"http": {"auth_mode": "local"}},
                "ai": {"skill_trust_mode": "verified"},
                "destinations": {
                    "discord_ops": {
                        "plugin": "discord.app",
                        "settings": {"channel_id": "111", "bot_token": "tok"},
                    }
                },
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
    try:
        # Pin publisher key & install signed .ebpack live
        await app.state.save_trusted_publisher(
            key_id=key_id, publisher="Platform Engineering", public_key_pem=pub_pem
        )
        res = await app.install_ebpack(arc_path.read_bytes(), overwrite=True)
        assert res["ok"] is True
        assert res["signature_status"] == "publisher_signed"

        # Branding, vocabulary, sandboxed Studio tab, and verified AI skill are all active
        ui = app.get_studio_ui_catalog()
        assert ui["branding"]["app_title"] == "OpsBridge"
        assert ui["vocabulary"]["group"] == "Service"
        assert ui["vocabulary"]["member"] == "Engineer"
        assert any(t["tab_id"] == "devops_ops.status_board" for t in ui["tabs"])

        skills_listing = app.ai.list_skills(include_disabled=True, include_rejected=True)
        skill_ids = {s["skill_id"] for s in skills_listing["skills"]}
        assert "devops_ops:incident-triage" in skill_ids

        # Apply starter recipe and bind to discord_ops destination
        rec_res = await app.apply_pack_recipe(
            "devops_ops",
            "service_health_monitor",
            overwrite=False,
            destination_id="discord_ops",
        )
        assert rec_res["applied"]["templates"] == ["service_health_digest"]
        assert rec_res["applied"]["routes"] == ["service_health_check"]
        assert app.config.routes["service_health_check"].destinations == ["discord_ops"]

        # Test live HTTP health poller & incident card formatter (with interactive button)
        health_srv = web.Application()

        async def _healthz(_req: web.Request) -> web.Response:
            return web.json_response({"ok": True})

        health_srv.router.add_get("/healthz", _healthz)
        async with TestServer(health_srv) as srv:
            poller = app.registry.pollers["devops_ops.health_check"]
            target = Target(
                target_id="api_gw",
                plugin="devops_ops.health_check",
                settings={
                    "service_name": "api-gateway",
                    "url": str(srv.make_url("/healthz")),
                    "expected_status": 200,
                },
            )
            events = await poller.poll(target)
            assert len(events) == 1
            assert events[0].event_type == "devops.service.status"
            assert events[0].data["healthy"] is True

            formatter = app.registry.formatters["devops_ops.incident_card"]
            msgs = formatter.format_batch(events)
            assert len(msgs) == 1
            assert "api-gateway" in msgs[0].title
            assert len(msgs[0].actions) == 1
            assert msgs[0].actions[0].action == "trigger_route"
            assert msgs[0].actions[0].ref == "service_health_check"

        # Test CI/CD relay ingestor publishes to the signed Core event bus
        ingestor = app.registry.ingestors["devops_ops.ci_relay"]
        ci_res = await ingestor.ingest(
            {
                "service": "billing-api",
                "status": "failed",
                "version": "v2.4.1",
                "environment": "production",
                "kind": "deploy",
            },
            target=Target(target_id="gh_actions", plugin="devops_ops.ci_relay"),
        )
        assert ci_res["ok"] is True
        assert ci_res["accepted"] == 1
        samples = app.get_event_samples("devops.deploy.completed")
        assert len(samples.get("devops.deploy.completed", [])) == 1
        assert samples["devops.deploy.completed"][0]["traits"]["severity"] == "error"
    finally:
        await app.shutdown()
