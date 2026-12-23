"""Unit tests for the Inara and EDSM plugins and multi-source enrichment."""

from __future__ import annotations

import logging
from typing import Any

from edbridge_elite.pack.server.plugins.edsm.enricher import EdsmEnricher
from edbridge_elite.pack.server.plugins.edsm.poller import EdsmPoller
from edbridge_elite.pack.server.plugins.inara.client import (
    normalize_commander_profile,
    rank_title,
)
from edbridge_elite.pack.server.plugins.inara.enricher import InaraEnricher
from edbridge_elite.pack.server.plugins.inara.poller import InaraPoller

from edbridge.core.bus import EventBus
from edbridge.core.events import InternalEvent
from edbridge.core.permissions import (
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.templates import ReportTemplate, preview_template
from edbridge.core.timers import TimerService


def _make_ctx(
    plugin_id: str, settings: dict[str, Any] | None = None
) -> tuple[PluginContext, StateStore]:
    state = StateStore(":memory:")
    bus = EventBus()
    timers = TimerService()
    guard = PermissionGuard(plugin_id, [Permission.STATE_READ, Permission.STATE_WRITE])
    ctx = PluginContext(
        plugin_id=plugin_id,
        settings=settings or {},
        guard=guard,
        state=ScopedState(guard, state),
        bus=ScopedEventBus(guard, bus),
        timers=ScopedTimers(guard, timers),
        logger=logging.getLogger(plugin_id),
        targets=TargetRegistry(),
    )
    return ctx, state


class _FakeInaraClient:
    api_key = "test-inara-key"
    commander_name = "Alice"

    async def get_commander_profile(
        self, search_name: str = "", *, force: bool = False
    ) -> dict[str, Any] | None:
        return normalize_commander_profile(
            {
                "userID": 42,
                "userName": "Alice",
                "commanderName": search_name or "Alice",
                "commanderRanksPilot": [
                    {"rankName": "combat", "rankValue": 7, "rankProgress": 0.4},
                    {"rankName": "trade", "rankValue": 8, "rankProgress": 1.0},
                ],
                "commanderSquadron": {"squadronName": "Frontier Haulers"},
                "preferredPowerName": "Felicia Winters",
            }
        )

    async def get_community_goals(self, *, force: bool = False) -> list[dict[str, Any]]:
        return [{"communitygoalName": "Test CG", "isCompleted": False}]


class _FakeEdsmClient:
    api_key = "test-edsm-key"
    commander_name = "Alice"

    async def get_system_bundle(
        self, system_name: str, **kwargs: Any
    ) -> dict[str, Any] | None:
        return {
            "id": 27,
            "id64": 10477373803,
            "name": system_name,
            "coords": {"x": 1.0, "y": 2.0, "z": 3.0},
            "information": {"population": 22780871769, "allegiance": "Federation"},
            "traffic": {"day": 145},
            "factionCount": 7,
            "stationCount": 14,
        }

    async def get_commander_bundle(
        self, commander_name: str = "", *, force: bool = False
    ) -> dict[str, Any] | None:
        return {
            "commanderName": commander_name or "Alice",
            "position": {"system": "Sol", "station": "Galileo"},
            "balance": 1500000000,
        }


def test_inara_rank_title_and_normalization() -> None:
    assert rank_title("combat", 7) == "Deadly"
    assert rank_title("trade", 8) == "Elite"
    assert rank_title("trade", 13) == "Elite V"
    prof = normalize_commander_profile(
        {
            "userID": 1,
            "commanderName": "Alice",
            "commanderRanksPilot": [{"rankName": "combat", "rankValue": 7, "rankProgress": 0.45}],
        }
    )
    assert prof["ranks"]["combat"]["title"] == "Deadly"
    assert prof["ranks"]["combat"]["progress"] == 45.0


async def test_multi_source_enrichment_combines_inara_and_edsm_into_template() -> None:
    ev = InternalEvent(
        event_type="ravencolonial.project.updated",
        source_id="raven_colonial",
        traits={
            "actor": {"name": "Alice", "kind": "commander"},
            "location": {"name": "Starport Alpha", "parent_name": "Sol"},
        },
        data={"project": {"buildName": "Starport Alpha", "systemName": "Sol"}},
    )
    ev = await InaraEnricher(_FakeInaraClient()).enrich(ev)  # type: ignore[arg-type]
    ev = await EdsmEnricher(_FakeEdsmClient()).enrich(ev)  # type: ignore[arg-type]

    assert ev.context["inara"]["ranks"]["trade"]["title"] == "Elite"
    assert ev.context["inara"]["squadron"]["squadronName"] == "Frontier Haulers"
    assert ev.context["edsm"]["information"]["allegiance"] == "Federation"
    assert ev.context["edsm"]["commander"]["balance"] == 1500000000
    assert ev.traits["location"]["coordinates"] == [1.0, 2.0, 3.0]

    tpl = ReportTemplate(
        template_id="combined",
        title="{{data.project.buildName}} ({{context.edsm.information.allegiance}})",
        body=(
            "CMDR {{actor.name}} — {{context.inara.ranks.trade.title}} "
            "({{context.inara.squadron.squadronName}})\n"
            "Pop: {{context.edsm.information.population | number}} | "
            "Traffic: {{context.edsm.traffic.day}}"
        ),
    )
    out = preview_template(tpl, [ev])
    msg = out["previews"][0]["message"]
    assert msg["title"] == "Starport Alpha (Federation)"
    assert "Elite (Frontier Haulers)" in msg["description"]
    assert "22,780,871,769" in msg["description"]


async def test_inara_and_edsm_pollers_emit_events() -> None:
    inara_ctx, inara_state = _make_ctx("inara")
    await inara_state.initialize()
    inara_poller = InaraPoller(inara_ctx, _FakeInaraClient())  # type: ignore[arg-type]
    evs = await inara_poller.poll(Target(target_id="me", plugin="inara.cmdr"), force=True)
    assert len(evs) == 1
    assert evs[0].event_type == "inara.commander.profile"
    cg_evs = await inara_poller.poll(
        Target(target_id="cgs", plugin="inara.community_goals"), force=True
    )
    assert len(cg_evs) == 1
    assert cg_evs[0].data["activeCount"] == 1
    await inara_state.close()

    edsm_ctx, edsm_state = _make_ctx("edsm")
    await edsm_state.initialize()
    edsm_poller = EdsmPoller(edsm_ctx, _FakeEdsmClient())  # type: ignore[arg-type]
    sys_evs = await edsm_poller.poll(
        Target(target_id="sol", plugin="edsm.system", settings={"system_name": "Sol"}),
        force=True,
    )
    assert len(sys_evs) == 1
    assert sys_evs[0].event_type == "edsm.system.snapshot"
    assert sys_evs[0].traits["location"]["coordinates"] == [1.0, 2.0, 3.0]
    cmdr_evs = await edsm_poller.poll(
        Target(target_id="me_edsm", plugin="edsm.cmdr"), force=True
    )
    assert len(cmdr_evs) == 1
    assert cmdr_evs[0].event_type == "edsm.commander.snapshot"
    await edsm_state.close()
