"""ContextProvider enriching Elite Dangerous events with Raven Colonial data."""

from __future__ import annotations

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import ContextProvider
from edbridge.plugins.raven_colonial.client import RavenColonialClient


class RavenColonialEnricher(ContextProvider):
    """Resolves (SystemAddress, MarketID) to a Raven Colonial project and stats."""

    def __init__(self, client: RavenColonialClient) -> None:
        self._client = client
        self._market_cache: dict[tuple[int, int], str] = {}

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        session = event.context.get("session", {})
        sys_addr = event.data.get("SystemAddress") or session.get("SystemAddress")
        market_id = event.data.get("MarketID") or session.get("MarketID")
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
        return event
