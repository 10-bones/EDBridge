"""Batch change-detection poller for Raven Colonial targets."""

from __future__ import annotations

import logging
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import TargetPoller
from edbridge.core.permissions import PluginContext
from edbridge.core.targets import Target

from .client import RavenColonialClient
from .enricher import project_to_traits
from .models import (
    FindMarketsOptions,
    FoundMarkets,
    MarketSummary,
    ProjectView,
)


def build_shopping_list(
    project: ProjectView,
    found_markets: FoundMarkets | None,
    fc_cargo: dict[str, dict[str, int]] | None = None,
) -> list[dict[str, Any]]:
    """Compute remaining materials, linked-FC stock, and closest selling market per item."""
    fc_totals: dict[str, int] = {}
    for cargo in (fc_cargo or {}).values():
        for k, v in cargo.items():
            fc_totals[k] = fc_totals.get(k, 0) + max(0, int(v))

    markets: list[MarketSummary] = sorted(
        (found_markets.markets if found_markets else []),
        key=lambda m: (m.distance, m.distanceToArrival),
    )

    rows: list[dict[str, Any]] = []
    for commodity, needed_raw in sorted(
        project.commodities.items(), key=lambda kv: (-int(kv[1]), kv[0])
    ):
        needed = int(needed_raw)
        if needed <= 0:
            continue
        in_fc = fc_totals.get(commodity, 0)
        net_needed = max(0, needed - in_fc)

        best_full: MarketSummary | None = None
        best_any: MarketSummary | None = None
        for m in markets:
            stock = int(m.supplies.get(commodity, 0))
            if stock <= 0:
                continue
            if best_any is None:
                best_any = m
            if stock >= net_needed and best_full is None:
                best_full = m
                break

        chosen = best_full or best_any
        closest: dict[str, Any] | None = None
        if chosen is not None:
            stock = int(chosen.supplies.get(commodity, 0))
            closest = {
                "marketId": chosen.marketId,
                "stationName": chosen.stationName,
                "systemName": chosen.systemName,
                "distance": round(chosen.distance, 2),
                "distanceToArrival": round(chosen.distanceToArrival, 1),
                "padSize": chosen.padSize,
                "surface": chosen.surface,
                "economy": chosen.economy,
                "stock": stock,
                "hasEnough": stock >= net_needed,
                "updatedAt": chosen.updatedAt,
            }

        rows.append(
            {
                "commodity": commodity,
                "needed": needed,
                "inFC": in_fc,
                "netNeeded": net_needed,
                "ready": commodity in project.ready,
                "closestMarket": closest,
            }
        )
    return rows

logger = logging.getLogger(__name__)

_PROJECT_TARGET_TYPES = (
    "raven_colonial.project",
    "raven_colonial.system",
    "raven_colonial.cmdr",
    "raven_colonial.chain",
)


class RavenColonialPoller(TargetPoller):
    """Polls registered Raven Colonial targets using lightweight batch /poll checks."""

    def __init__(self, ctx: PluginContext, client: RavenColonialClient) -> None:
        self._ctx = ctx
        self._client = client

    async def resolve_build_ids(self, target: Target) -> list[str]:
        """Resolve a target into the list of Raven Colonial buildIds it covers."""
        s = target.settings
        if target.plugin == "raven_colonial.project":
            bid = str(s.get("build_id", "")).strip()
            return [bid] if bid else []
        if target.plugin == "raven_colonial.system":
            sys_key = s.get("system_address") or s.get("system_name")
            if not sys_key:
                return []
            refs = await self._client.get_system_projects(sys_key)
            return [r.buildId for r in refs if not r.complete]
        if target.plugin == "raven_colonial.cmdr":
            cmdr = str(s.get("cmdr", "")).strip()
            if not cmdr and self._client.api_key:
                settings = await self._client.get_cmdr_settings()
                if settings and settings.cmdr:
                    cmdr = settings.cmdr
            if not cmdr:
                return []
            refs = await self._client.get_cmdr_refs(cmdr)
            return [r.buildId for r in refs if not r.complete]
        if target.plugin == "raven_colonial.chain":
            cid = str(s.get("chain_id", "")).strip()
            if not cid:
                return []
            chain = await self._client.get_chain(cid)
            if chain is None:
                return []
            ids: list[str] = []
            for sys_obj in chain.systems:
                sys_name = sys_obj.get("name") or sys_obj.get("id64")
                if sys_name:
                    refs = await self._client.get_system_projects(sys_name)
                    ids.extend(r.buildId for r in refs if not r.complete)
            return list(dict.fromkeys(ids))
        return []

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        """Poll a single target (used by timed and manual routes)."""
        if target.plugin == "raven_colonial.fc":
            return await self._poll_fc(target, force=force)
        build_ids = await self.resolve_build_ids(target)
        if not build_ids:
            return []
        return await self._poll_builds_for_target(
            target.target_id,
            build_ids,
            force=force,
            trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
        )

    async def poll_all_registered(self) -> None:
        """Background pull cycle: one batch POST /api/project/poll across all targets."""
        if self._ctx.targets is None:
            return
        build_to_targets: dict[str, list[str]] = {}
        for ttype in _PROJECT_TARGET_TYPES:
            for target in self._ctx.targets.find_by_plugin(ttype, enabled_only=True):
                for bid in await self.resolve_build_ids(target):
                    build_to_targets.setdefault(bid, []).append(target.target_id)

        if not build_to_targets:
            return

        timestamps = await self._client.poll_projects(list(build_to_targets.keys()))
        last_seen: dict[str, str] = await self._ctx.state.get("build_timestamps", {})
        changed = [bid for bid, ts in timestamps.items() if last_seen.get(bid) != ts]
        if not changed:
            return

        for bid in changed:
            project = await self._client.get_project(bid)
            if project is None:
                continue
            stats = await self._client.get_project_stats(bid)
            event_type, delta = await self._diff_and_save(project, timestamps.get(bid))
            for tid in build_to_targets[bid]:
                ev = InternalEvent(
                    event_type=event_type,
                    extends="core.progress",
                    source_id="raven_colonial",
                    target_id=tid,
                    trigger_mode=TriggerMode.EVENT_DRIVEN,
                    traits=project_to_traits(project).to_dict(),
                    data={
                        "buildId": project.buildId,
                        "deltaDelivered": delta,
                        "project": project.model_dump(mode="json"),
                        "stats": stats.model_dump(mode="json") if stats else None,
                    },
                )
                await self._ctx.bus.publish(ev)

    async def _poll_builds_for_target(
        self,
        target_id: str,
        build_ids: list[str],
        *,
        force: bool,
        trigger_mode: TriggerMode,
    ) -> list[InternalEvent]:
        timestamps = await self._client.poll_projects(build_ids)
        last_seen: dict[str, str] = await self._ctx.state.get("build_timestamps", {})
        events: list[InternalEvent] = []
        for bid in build_ids:
            ts = timestamps.get(bid)
            if not force and ts is not None and last_seen.get(bid) == ts:
                continue
            project = await self._client.get_project(bid)
            if project is None:
                continue
            stats = await self._client.get_project_stats(bid)
            fc_cargo = await self._client.get_project_fc_cargo(bid)
            found_markets = None
            if self._ctx.settings.get("include_markets", True) and not project.complete:
                opts = FindMarketsOptions(
                    shipSize=str(self._ctx.settings.get("market_ship_size", "large")),
                    maxDistance=int(self._ctx.settings.get("market_max_distance", 50)),
                    noSurface=bool(self._ctx.settings.get("market_no_surface", False)),
                    noFC=bool(self._ctx.settings.get("market_no_fc", True)),
                    requireNeed=bool(self._ctx.settings.get("market_require_need", False)),
                )
                found_markets = await self._client.find_project_markets(bid, opts)
            shopping = build_shopping_list(project, found_markets, fc_cargo)
            event_type, delta = await self._diff_and_save(project, ts)
            if force:
                event_type = "ravencolonial.project.snapshot"
            events.append(
                InternalEvent(
                    event_type=event_type,
                    extends="core.progress",
                    source_id="raven_colonial",
                    target_id=target_id,
                    trigger_mode=trigger_mode,
                    traits=project_to_traits(project).to_dict(),
                    data={
                        "buildId": project.buildId,
                        "deltaDelivered": delta,
                        "project": project.model_dump(mode="json"),
                        "stats": stats.model_dump(mode="json") if stats else None,
                        "fcCargo": fc_cargo,
                        "markets": found_markets.model_dump(mode="json") if found_markets else None,
                        "shoppingList": shopping,
                    },
                )
            )
        return events

    async def _diff_and_save(self, project: ProjectView, remote_ts: str | None) -> tuple[str, int]:
        last_seen: dict[str, str] = await self._ctx.state.get("build_timestamps", {})
        snapshots: dict[str, dict[str, Any]] = await self._ctx.state.get("build_snapshots", {})
        prev = snapshots.get(project.buildId)
        delta = 0
        was_complete = False
        if prev is not None:
            delta = max(0, int(prev.get("sumNeed", project.sumNeed)) - project.sumNeed)
            was_complete = bool(prev.get("complete", False))

        if remote_ts:
            last_seen[project.buildId] = remote_ts
            await self._ctx.state.set("build_timestamps", last_seen)
        snapshots[project.buildId] = {
            "sumNeed": project.sumNeed,
            "complete": project.complete,
        }
        await self._ctx.state.set("build_snapshots", snapshots)

        if project.complete and not was_complete:
            return "ravencolonial.project.completed", delta
        return "ravencolonial.project.updated", delta

    async def _poll_fc(self, target: Target, *, force: bool) -> list[InternalEvent]:
        market_id = target.settings.get("market_id")
        if not market_id:
            return []
        fc = await self._client.get_fleet_carrier(int(market_id))
        if fc is None:
            return []
        fc_state: dict[str, str] = await self._ctx.state.get("fc_timestamps", {})
        key = str(market_id)
        if not force and fc.lastRefresh and fc_state.get(key) == fc.lastRefresh:
            return []
        if fc.lastRefresh:
            fc_state[key] = fc.lastRefresh
            await self._ctx.state.set("fc_timestamps", fc_state)
        return [
            InternalEvent(
                event_type="ravencolonial.fc.updated",
                source_id="raven_colonial",
                target_id=target.target_id,
                trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                data={"fc": fc.model_dump(mode="json")},
            )
        ]
