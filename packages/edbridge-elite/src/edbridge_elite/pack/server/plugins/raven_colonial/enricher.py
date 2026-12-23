"""ContextProvider enriching Elite Dangerous events with Raven Colonial data."""

from __future__ import annotations

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import ContextProvider
from edbridge.core.schema import (
    InventoryTrait,
    LocationTrait,
    ProgressTrait,
    QuantityTrait,
    StatusTrait,
    TraitSet,
)

from .client import RavenColonialClient
from .models import ProjectView


def project_to_traits(project: ProjectView) -> TraitSet:
    """Convert a Raven Colonial ProjectView into portable Core Traits."""
    items = [
        QuantityTrait(key=k, label=k, value=int(v), unit="t")
        for k, v in project.commodities.items()
        if int(v) > 0
    ]
    return TraitSet(
        location=LocationTrait(
            id=str(project.marketId or project.buildId),
            name=project.buildName,
            parent_id=str(project.systemAddress) if project.systemAddress else None,
            parent_name=project.systemName,
            external_ids={
                "ed_system_address": project.systemAddress,
                "ed_market_id": project.marketId,
                "rc_build_id": project.buildId,
            },
        ),
        progress=ProgressTrait(
            label=project.buildName,
            current=project.delivered,
            target=project.maxNeed,
            remaining=project.sumNeed,
            percent=project.percent_complete,
            completed=project.complete,
            unit="t",
            due_at=project.timeDue,
        ),
        inventory=InventoryTrait(items=items, total=project.sumNeed, unit="t"),
        status=StatusTrait(state="completed" if project.complete else "active"),
    )


class RavenColonialEnricher(ContextProvider):
    """Resolves (SystemAddress, MarketID) to a Raven Colonial project and stats."""

    def __init__(self, client: RavenColonialClient) -> None:
        self._client = client
        self._market_cache: dict[tuple[int, int], str] = {}

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        session = event.context.get("session", {})
        loc_ext = (event.traits.get("location") or {}).get("external_ids") or {}
        sys_addr = (
            event.data.get("SystemAddress")
            or session.get("SystemAddress")
            or loc_ext.get("ed_system_address")
        )
        market_id = (
            event.data.get("MarketID") or session.get("MarketID") or loc_ext.get("ed_market_id")
        )
        if not sys_addr or not market_id:
            return event

        key = (int(sys_addr), int(market_id))
        build_id = self._market_cache.get(key)
        project = None
        if build_id:
            project = await self._client.get_project(build_id)
        if project is None:
            project = await self._client.get_project_by_market(*key)
            if project is None:
                return event
            self._market_cache[key] = project.buildId

        stats = await self._client.get_project_stats(project.buildId)
        event.context["raven_colonial"] = {
            "project": project.model_dump(mode="json"),
            "stats": stats.model_dump(mode="json") if stats else None,
        }
        # Merge Core Traits (preserve source inventory/actor while adding progress & remaining)
        proj_traits = project_to_traits(project)
        existing = TraitSet.model_validate(event.traits or {})
        merged = existing.model_dump()
        merged["progress"] = proj_traits.progress.model_dump() if proj_traits.progress else None
        merged["status"] = proj_traits.status.model_dump() if proj_traits.status else None
        if not merged.get("location") and proj_traits.location:
            merged["location"] = proj_traits.location.model_dump()
        event.traits = TraitSet.model_validate(merged).to_dict()
        return event
