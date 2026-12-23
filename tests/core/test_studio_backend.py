"""Tests for Milestone A: schema/traits, CommonMark markup, templates, auth, and Studio API."""

from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
from edbridge_elite import get_plugins as get_elite_plugins

from edbridge.core.app import BridgeApp
from edbridge.core.auth import hash_password, verify_password
from edbridge.core.config import load_config
from edbridge.core.config_manager import MASK_SENTINEL, ensure_default_config
from edbridge.core.events import InternalEvent
from edbridge.core.markup import (
    render_discord,
    render_html,
    render_plain,
    render_slack,
    to_commonmark_xml,
)
from edbridge.core.schema import (
    ActorTrait,
    InventoryTrait,
    ProgressTrait,
    QuantityTrait,
    ReportDataset,
    SourceRecord,
    TraitSet,
    TypeRegistry,
)
from edbridge.core.templates import ReportTemplate, TemplateField, preview_template
from edbridge.interfaces.http.server import create_web_app
from edbridge.plugins import get_builtin_plugins


def test_core_traits_source_record_and_dataset() -> None:
    src = SourceRecord(
        type_id="ed.journal.ColonisationContribution",
        source_type="edmc",
        source_id="elite_dangerous.edmc",
        traits=TraitSet(
            actor=ActorTrait(id="F1", name="Alice", kind="commander"),
            inventory=InventoryTrait(
                items=[QuantityTrait(key="steel", label="Steel", value=720, unit="t")]
            ),
            progress=ProgressTrait(
                label="Alpha", current=5000, target=10000, remaining=5000, percent=50.0
            ),
        ),
    )
    ev = src.to_event(extends="core.activity")
    assert ev.traits["actor"]["name"] == "Alice"
    assert ev.traits["inventory"]["total"] == 720
    ds = ReportDataset.from_events("r1", [ev])
    assert ds.aggregates["inventory_sum"] == 720.0

    reg = TypeRegistry()
    assert reg.is_subtype("core.activity", "core.record")
    assert not reg.is_subtype("core.record", "core.activity")


def test_commonmark_markup_renderers_and_xml() -> None:
    sample = (
        "Delivered **720t** of `steel` to [Sol](https://example.com) [[ts:2026-12-17T20:00:00Z:R]]"
    )
    assert "<t:" in render_discord(sample)
    assert "*720t*" in render_slack(sample)
    assert "<https://example.com|Sol>" in render_slack(sample)
    html_out = render_html(sample)
    assert "<strong>720t</strong>" in html_out
    assert "<time" in html_out
    # XSS stripped (html=False)
    assert "<script>" not in render_html("<script>alert(1)</script>**ok**")
    assert "720t" in render_plain(sample)
    xml = to_commonmark_xml("**hi** and `code`")
    assert "<document" in xml and "<strong" in xml and "<code" in xml
    # Newlines, extra blank lines, underline, subtext, and code preservation
    rich = "Line 1\nLine 2\n\n\n__under__\n-# small note\n`__keep__`"
    rich_html = render_html(rich)
    assert "<br" in rich_html
    assert "edb-blank" in rich_html
    assert "<u>under</u>" in rich_html
    assert "edb-subtext" in rich_html
    assert "<code>__keep__</code>" in rich_html
    assert render_plain(rich).startswith("Line 1\nLine 2")


def test_safe_report_template_preview() -> None:
    ev = InternalEvent(
        event_type="ed.journal.ColonisationContribution",
        source_id="elite_dangerous.edmc",
        traits={
            "actor": {"name": "Alice"},
            "progress": {"label": "Alpha", "percent": 50.0, "remaining": 5000},
            "inventory": {"items": [{"label": "Steel", "value": 720, "unit": "t"}]},
        },
        data={"Contributions": [{"Amount": 720}, {"Amount": 280}]},
    )
    tpl = ReportTemplate(
        template_id="custom",
        title="Delivery to {{progress.label}}",
        body="By **{{actor.name}}** — total **{{sum(data.Contributions[].Amount) | number}}t**",
        fields=[
            TemplateField(
                name="Progress",
                value="`{{progress.percent | progress_bar:10}}` {{progress.percent | percent}}",
                inline=True,
            ),
            TemplateField(name="Cargo", value="{{inventory.items | top_list:3}}"),
            TemplateField(name="First", value="{{data.Contributions[0].Amount | number}}t"),
        ],
    )
    out = preview_template(tpl, [ev])
    assert out["count"] == 1
    msg = out["previews"][0]["message"]
    assert msg["title"] == "Delivery to Alpha"
    assert "1,000t" in msg["description"]
    assert "50.0%" in msg["fields"][0]["value"]
    assert "Steel" in msg["fields"][1]["value"]
    assert msg["fields"][2]["value"] == "720t"


def test_scrypt_password_hashing() -> None:
    h = hash_password("super-secret")
    assert verify_password("super-secret", h)
    assert not verify_password("wrong", h)


async def test_studio_api_setup_auth_config_mask_and_reload(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    all_plugins = [*get_builtin_plugins(), *get_elite_plugins()]
    assert ensure_default_config(cfg_path, plugins=all_plugins)
    cfg = load_config(cfg_path)
    cfg.app.database_path = str(tmp_path / "studio.db")
    cfg.interfaces.http.auth_mode = "remote"
    cfg.plugins["raven_colonial"].settings["poll_interval_seconds"] = 0

    bridge = BridgeApp(cfg, plugins=all_plugins, config_path=cfg_path)
    await bridge.startup()
    web_app = create_web_app(bridge, api_token="", ui_enabled=True)

    async with TestClient(TestServer(web_app)) as client:
        st = await (await client.get("/api/v1/auth/status")).json()
        assert st["needs_setup"] is True
        assert st["authenticated"] is False

        # Run first-time setup
        setup = await client.post(
            "/api/v1/auth/setup",
            json={
                "auth_mode": "remote",
                "username": "admin",
                "password": "password123",
                "cmdr_name": "Alice",
                "discord_webhook": "https://discord.com/api/webhooks/1/secret",
            },
        )
        assert setup.status == 200
        assert "my_edmc" in [t["target_id"] for t in bridge.list_targets()]

        # Session cookie now authenticates schema & masked config
        schemas = await client.get("/api/v1/schemas")
        assert schemas.status == 200
        sdata = await schemas.json()
        assert "progress" in sdata["type_catalog"]["traits"]
        assert "discord.webhook" in sdata["config_schemas"]["destinations"]

        # Save a secret directly into config and verify masking preserves it
        raw_cfg = await (await client.get("/api/v1/config")).json()
        raw_cfg["config"]["destinations"]["direct_wh"] = {
            "plugin": "discord.webhook",
            "enabled": True,
            "settings": {"webhook_url": "https://discord.com/api/webhooks/2/rawsecret"},
        }
        put = await client.put("/api/v1/config", json={"config": raw_cfg["config"]})
        assert put.status == 200
        masked = (await put.json())["config"]
        assert masked["destinations"]["direct_wh"]["settings"]["webhook_url"] == MASK_SENTINEL

        # Save a custom template & verify it registers as a formatter
        t_put = await client.put(
            "/api/v1/templates/my_card",
            json={"name": "My Card", "title": "Hi {{actor.name}}"},
        )
        assert t_put.status == 200
        assert "my_card" in bridge.registry.formatters

    await bridge.shutdown()
