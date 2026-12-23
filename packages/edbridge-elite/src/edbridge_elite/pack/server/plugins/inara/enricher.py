"""ContextProvider enriching events with Inara commander profile data."""

from __future__ import annotations

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import ContextProvider
from edbridge.core.schema import ActorTrait, TraitSet

from .client import InaraClient


def _extract_commander_name(event: InternalEvent, default_cmdr: str) -> str:
    actor = event.traits.get("actor") if isinstance(event.traits, dict) else None
    if isinstance(actor, dict) and actor.get("name"):
        return str(actor["name"]).strip()
    data = event.data if isinstance(event.data, dict) else {}
    for key in ("commanderName", "cmdr", "Commander", "commander"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    proj = data.get("project")
    if isinstance(proj, dict) and proj.get("architectName"):
        return str(proj["architectName"]).strip()
    session = event.context.get("session") if isinstance(event.context, dict) else None
    if isinstance(session, dict) and session.get("Commander"):
        return str(session["Commander"]).strip()
    return default_cmdr.strip()


class InaraEnricher(ContextProvider):
    """Attaches ``event.context['inara']`` with the commander's ranks, squadron, ship, and power."""

    def __init__(self, client: InaraClient) -> None:
        self._client = client

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        if not self._client.api_key:
            return event
        cmdr = _extract_commander_name(event, self._client.commander_name)
        profile = await self._client.get_commander_profile(cmdr)
        if profile is None:
            return event

        event.context["inara"] = profile

        existing = TraitSet.model_validate(event.traits or {})
        if existing.actor is None and profile.get("commanderName"):
            merged = existing.model_dump()
            merged["actor"] = ActorTrait(
                id=str(profile.get("userID") or ""),
                name=str(profile["commanderName"]),
                kind="commander",
                external_ids={"inara_user_id": profile.get("userID")},
            ).model_dump()
            event.traits = TraitSet.model_validate(merged).to_dict()
        return event
