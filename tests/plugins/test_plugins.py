"""Tests for Discord, Raven Colonial, and Elite Dangerous plugins."""

import json
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from edbridge_elite import get_plugins as get_elite_plugins
from edbridge_elite.pack.server.plugins.raven_colonial.models import normalize_commodity

from edbridge.core.app import BridgeApp
from edbridge.core.config import (
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    PluginEntryConfig,
    RouteEntryConfig,
    RouteFilterConfig,
    TargetEntryConfig,
)
from edbridge.core.events import (
    InternalEvent,
    MessageAction,
    MessageField,
    OutboundMessage,
)
from edbridge.plugins import get_builtin_plugins
from edbridge.plugins.discord.embeds import MAX_TITLE, build_embed


def test_discord_embed_truncates_and_ignores_actions() -> None:
    msg = OutboundMessage(
        title="X" * 400,
        description="Hello",
        fields=[MessageField(name=f"F{i}", value="V" * 10) for i in range(30)],
        actions=[MessageAction(label="Refresh", action="trigger_route", ref="r1")],
    )
    embed = build_embed(msg)
    assert len(embed["title"]) == MAX_TITLE
    assert len(embed["fields"]) == 25
    assert "actions" not in embed
    assert "components" not in embed


def test_normalize_commodity() -> None:
    assert normalize_commodity("$liquidoxygen_name;") == "liquidoxygen"
    assert normalize_commodity("Liquid Oxygen") == "liquidoxygen"
    assert normalize_commodity("STEEL") == "steel"


async def test_discord_webhook_post_patch_404_and_429(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    state = {"rate_limited": True, "next_id": 100, "missing_id": "100"}

    async def handle_post(request: web.Request) -> web.Response:
        calls.append(("POST", request.path_qs))
        if state["rate_limited"]:
            state["rate_limited"] = False
            return web.json_response({"retry_after": 0.01}, status=429)
        mid = str(state["next_id"])
        state["next_id"] += 1
        return web.json_response({"id": mid})

    async def handle_patch(request: web.Request) -> web.Response:
        mid = request.match_info["mid"]
        calls.append(("PATCH", mid))
        if mid == state["missing_id"]:
            state["missing_id"] = ""
            return web.json_response({"message": "Unknown Message"}, status=404)
        return web.json_response({"id": mid})

    mock = web.Application()
    mock.router.add_post("/wh/1/tok", handle_post)
    mock.router.add_patch("/wh/1/tok/messages/{mid}", handle_patch)

    async with TestServer(mock) as server:
        wh_url = str(server.make_url("/wh/1/tok"))
        cfg = BridgeConfig(
            app=AppSettings(database_path=str(tmp_path / "disc.db")),
            plugins={
                "elite_dangerous": PluginEntryConfig(enabled=False),
                "raven_colonial": PluginEntryConfig(enabled=False),
                "discord": PluginEntryConfig(enabled=True),
            },
        )
        app = BridgeApp(cfg, plugins=get_builtin_plugins())
        await app.startup(start_sources=False, start_interfaces=False)
        try:
            sink = app.registry.sinks["discord.webhook"]
            msg = OutboundMessage(title="Status", post_mode="update_or_create", update_key="k1")
            # First call hits 429 then succeeds with id 100
            r1 = await sink.send(msg, destination_id="d1", settings={"webhook_url": wh_url})
            assert r1.success and r1.external_message_id == "100" and not r1.updated

            # Second call tries PATCH 100 -> 404 -> falls back to POST -> id 101
            r2 = await sink.send(msg, destination_id="d1", settings={"webhook_url": wh_url})
            assert r2.success and r2.external_message_id == "101" and not r2.updated

            # Third call tries PATCH 101 -> 200
            r3 = await sink.send(msg, destination_id="d1", settings={"webhook_url": wh_url})
            assert r3.success and r3.external_message_id == "101" and r3.updated
        finally:
            await app.shutdown()


async def test_edmc_enrich_discord_and_recorder_safeguard(tmp_path: Path) -> None:
    rc_calls: list[tuple[str, str, Any]] = []
    discord_posts: list[dict[str, Any]] = []
    rc_state = {"ts": "2026-12-17T01:00:00Z", "sumNeed": 5000, "complete": False}

    def project_payload() -> dict[str, Any]:
        return {
            "buildId": "b-1",
            "buildType": "coriolis",
            "buildName": "Starport Alpha",
            "systemName": "Sol",
            "systemAddress": 10477373803,
            "marketId": 3950001,
            "sumNeed": rc_state["sumNeed"],
            "maxNeed": 10000,
            "complete": rc_state["complete"],
            "commodities": {"steel": rc_state["sumNeed"]},
            "ready": [],
            "linkedFC": [],
        }

    mock = web.Application()

    async def rc_poll(req: web.Request) -> web.Response:
        ids = await req.json()
        return web.json_response({bid: rc_state["ts"] for bid in ids})

    async def rc_proj(_: web.Request) -> web.Response:
        return web.json_response(project_payload())

    async def rc_stats(_: web.Request) -> web.Response:
        return web.json_response(
            {"buildId": "b-1", "totalCargo": 5000, "totalDeliveries": 10, "cmdrs": {"alice": 5000}}
        )

    async def rc_by_market(_: web.Request) -> web.Response:
        return web.json_response(project_payload())

    async def rc_contrib(req: web.Request) -> web.Response:
        rc_calls.append(("CONTRIB", req.path, await req.json()))
        return web.json_response({"ok": True})

    async def rc_patch(req: web.Request) -> web.Response:
        rc_calls.append(("PATCH", req.path, await req.json()))
        return web.json_response(project_payload())

    async def rc_complete(req: web.Request) -> web.Response:
        rc_calls.append(("COMPLETE", req.path, None))
        return web.json_response({"ok": True})

    async def disc_post(req: web.Request) -> web.Response:
        discord_posts.append(await req.json())
        return web.json_response({"id": str(len(discord_posts))})

    mock.router.add_post("/api/project/poll", rc_poll)
    mock.router.add_get("/api/project/{buildId}", rc_proj)
    mock.router.add_get("/api/project/{buildId}/stats", rc_stats)
    mock.router.add_patch("/api/project/{buildId}", rc_patch)
    mock.router.add_post("/api/project/{buildId}/complete", rc_complete)
    mock.router.add_get("/api/System/{id64}/{marketId}", rc_by_market)
    mock.router.add_post("/api/system/{id64}/{marketId}/contribute/{cmdr}", rc_contrib)
    mock.router.add_post("/wh/1/tok", disc_post)

    async with TestServer(mock) as server:
        base_url = str(server.make_url("")).rstrip("/")
        cfg = BridgeConfig(
            app=AppSettings(database_path=str(tmp_path / "e2e.db")),
            plugins={
                "raven_colonial": PluginEntryConfig(
                    enabled=True,
                    settings={"base_url": base_url, "api_key": "k", "poll_interval_seconds": 0},
                )
            },
            targets={
                "edmc1": TargetEntryConfig(
                    plugin="elite_dangerous.edmc",
                    settings={
                        "cmdr": "Alice",
                        "ingest_token": "tok-1",
                        "events": ["ColonisationContribution", "ColonisationConstructionDepot"],
                    },
                ),
                "proj1": TargetEntryConfig(
                    plugin="raven_colonial.project", settings={"build_id": "b-1"}
                ),
            },
            destinations={
                "feed": DestinationEntryConfig(
                    plugin="discord.webhook", settings={"webhook_url": f"{base_url}/wh/1/tok"}
                ),
                "rc_rec": DestinationEntryConfig(plugin="raven_colonial.recorder", enabled=True),
            },
            routes={
                "live": RouteEntryConfig(
                    mode="event_driven",
                    targets=["edmc1"],
                    filters=RouteFilterConfig(event_types=["ed.journal.ColonisationContribution"]),
                    enrichers=["raven_colonial"],
                    formatter="raven_colonial.delivery",
                    destinations=["feed"],
                ),
                "record": RouteEntryConfig(
                    mode="event_driven",
                    targets=["edmc1"],
                    filters=RouteFilterConfig(
                        event_types=[
                            "ed.journal.ColonisationContribution",
                            "ed.journal.ColonisationConstructionDepot",
                        ]
                    ),
                    formatter="raven_colonial.raw",
                    destinations=["rc_rec"],
                    is_recorder=True,
                ),
            },
        )
        app = BridgeApp(cfg, plugins=[*get_builtin_plugins(), *get_elite_plugins()])
        await app.startup()
        try:
            # 1. auto_record=False -> posts enriched embed, does NOT record
            r1 = await app.ingest_events(
                "elite_dangerous.edmc",
                "tok-1",
                {
                    "protocol_version": 1,
                    "source": "elite_dangerous.edmc",
                    "commander": {"name": "Alice", "fid": "F1"},
                    "options": {"auto_record": False, "auto_post": True},
                    "events": [
                        {
                            "event_id": "ev-1",
                            "kind": "journal",
                            "state": {"SystemAddress": 10477373803, "MarketID": 3950001},
                            "entry": {
                                "event": "ColonisationContribution",
                                "Contributions": [{"Name": "$steel_name;", "Amount": 720}],
                            },
                        }
                    ],
                },
            )
            assert r1["accepted"] == 1
            await app.bus.drain()
            assert len(discord_posts) == 1
            assert "Starport Alpha" in discord_posts[0]["embeds"][0]["title"]
            assert len(rc_calls) == 0

            # 2. Duplicate event_id is ignored
            r_dup = await app.ingest_events(
                "elite_dangerous.edmc",
                "tok-1",
                {
                    "protocol_version": 1,
                    "source": "elite_dangerous.edmc",
                    "commander": {"name": "Alice", "fid": "F1"},
                    "events": [
                        {
                            "event_id": "ev-1",
                            "kind": "journal",
                            "entry": {"event": "ColonisationContribution"},
                        }
                    ],
                },
            )
            assert r_dup["duplicates"] == 1

            # 3. auto_record=True, auto_post=False -> records contribution & depot complete
            await app.ingest_events(
                "elite_dangerous.edmc",
                "tok-1",
                {
                    "protocol_version": 1,
                    "source": "elite_dangerous.edmc",
                    "commander": {"name": "Alice", "fid": "F1"},
                    "options": {"auto_record": True, "auto_post": False},
                    "events": [
                        {
                            "event_id": "ev-2",
                            "kind": "journal",
                            "entry": {
                                "event": "ColonisationContribution",
                                "Contributions": [{"Name": "$steel_name;", "Amount": 500}],
                            },
                        },
                        {
                            "event_id": "ev-3",
                            "kind": "journal",
                            "entry": {
                                "event": "ColonisationConstructionDepot",
                                "ConstructionComplete": True,
                                "ResourcesRequired": [
                                    {
                                        "Name": "$steel_name;",
                                        "RequiredAmount": 10,
                                        "ProvidedAmount": 10,
                                    }
                                ],
                            },
                        },
                    ],
                },
            )
            await app.bus.drain()
            assert len(discord_posts) == 1
            assert [c[0] for c in rc_calls] == ["CONTRIB", "PATCH", "COMPLETE"]

            # 4. Raven Colonial batch poll detects timestamp change & delta
            rc_plugin: Any = app.registry.plugins["raven_colonial"]
            seen_events: list[InternalEvent] = []

            async def _cap(ev: InternalEvent) -> None:
                seen_events.append(ev)

            app.bus.subscribe("ravencolonial.*", _cap, owner_id="test")
            await rc_plugin.poller.poll_all_registered()
            await app.bus.drain()
            assert len(seen_events) == 1

            # Same timestamp -> no new event
            await rc_plugin.poller.poll_all_registered()
            await app.bus.drain()
            assert len(seen_events) == 1

            # New timestamp + lower sumNeed -> deltaDelivered == 1000
            rc_state["ts"] = "2026-12-17T02:00:00Z"
            rc_state["sumNeed"] = 4000
            await rc_plugin.poller.poll_all_registered()
            await app.bus.drain()
            assert len(seen_events) == 2
            assert seen_events[-1].data["deltaDelivered"] == 1000
        finally:
            await app.shutdown()


async def test_journal_watcher_rollover_and_checkpoints(tmp_path: Path) -> None:
    jdir = tmp_path / "journals"
    jdir.mkdir()
    j1 = jdir / "Journal.2026-12-17T010000.01.log"
    j1.write_text(
        json.dumps({"event": "Commander", "Name": "Bob", "FID": "F2"})
        + "\n"
        + json.dumps({"event": "Docked", "StationName": "Port 1", "MarketID": 99})
        + "\n",
        encoding="utf-8",
    )

    cfg = BridgeConfig(
        app=AppSettings(database_path=str(tmp_path / "j.db")),
        plugins={
            "raven_colonial": PluginEntryConfig(enabled=False),
            "discord": PluginEntryConfig(enabled=False),
        },
        targets={
            "j": TargetEntryConfig(
                plugin="elite_dangerous.journal",
                settings={"path": str(jdir), "start_at_end": True, "events": ["FSDJump", "Docked"]},
            )
        },
    )
    app = BridgeApp(cfg, plugins=[*get_builtin_plugins(), *get_elite_plugins()])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        ed: Any = app.registry.plugins["elite_dangerous"]
        target = app.targets.get("j")
        assert target is not None
        seen: list[InternalEvent] = []

        async def _cap(ev: InternalEvent) -> None:
            seen.append(ev)

        app.bus.subscribe("ed.journal.*", _cap, owner_id="test")

        # Initial poll seeds session state without emitting historical lines
        await ed.journal.poll_target(target)
        await app.bus.drain()
        assert seen == []
        assert ed.sessions.get("j").Commander == "Bob"

        # Append to j1 AND create j2 (rollover)
        with j1.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "FSDJump", "StarSystem": "Achenar"}) + "\n")
        j2 = jdir / "Journal.2026-12-17T020000.01.log"
        j2.write_text(
            json.dumps({"event": "Docked", "StationName": "Port 2", "MarketID": 100}) + "\n",
            encoding="utf-8",
        )
        await ed.journal.poll_target(target)
        await app.bus.drain()
        assert [e.event_type for e in seen] == ["ed.journal.FSDJump", "ed.journal.Docked"]
    finally:
        await app.shutdown()


def test_build_shopping_list_picks_closest_full_stock_and_accounts_for_fc() -> None:
    from edbridge_elite.pack.server.plugins.raven_colonial.models import (
        FoundMarkets,
        MarketSummary,
        ProjectView,
    )
    from edbridge_elite.pack.server.plugins.raven_colonial.poller import build_shopping_list

    proj = ProjectView(
        buildId="b1",
        buildName="Alpha",
        systemName="Sol",
        commodities={"steel": 1000, "titanium": 500, "gold": 200},
    )
    found = FoundMarkets(
        systemName="Sol",
        markets=[
            MarketSummary(
                marketId=1,
                stationName="Close Partial",
                systemName="Sol",
                distance=0.0,
                distanceToArrival=100,
                padSize="large",
                supplies={"steel": 100},
            ),
            MarketSummary(
                marketId=2,
                stationName="Slightly Further Full",
                systemName="Alpha Centauri",
                distance=4.3,
                distanceToArrival=200,
                padSize="large",
                supplies={"steel": 5000, "titanium": 100},
            ),
        ],
    )
    fc_cargo = {"FC-1": {"steel": 400}}  # net steel needed = 600
    rows = {r["commodity"]: r for r in build_shopping_list(proj, found, fc_cargo)}

    assert rows["steel"]["inFC"] == 400
    assert rows["steel"]["netNeeded"] == 600
    assert rows["steel"]["closestMarket"]["stationName"] == "Slightly Further Full"
    assert rows["steel"]["closestMarket"]["hasEnough"] is True

    assert rows["titanium"]["closestMarket"]["stationName"] == "Slightly Further Full"
    assert rows["titanium"]["closestMarket"]["hasEnough"] is False

    assert rows["gold"]["closestMarket"] is None


async def test_builtin_schema_catalog_exposes_samples_and_trust() -> None:
    cfg = BridgeConfig(app=AppSettings(database_path=":memory:"))
    app = BridgeApp(cfg, plugins=[*get_builtin_plugins(), *get_elite_plugins()])
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        catalog = app.get_schema_catalog()
        status = app.get_status()
        assert catalog["plugin_api_version"] == status["plugin_api_version"]
        assert catalog["plugins"]
        for entry in catalog["plugins"]:
            assert entry["trust"]["status"] == "builtin"
            assert entry["api_version"]
            assert entry["alignment"]["ok"] is True

        plugin_types = [
            t for t in catalog["type_catalog"]["types"] if t.get("plugin_id") != "core"
        ]
        assert plugin_types
        missing_samples = [t["type_id"] for t in plugin_types if not t.get("sample")]
        assert missing_samples == []
    finally:
        await app.shutdown()
