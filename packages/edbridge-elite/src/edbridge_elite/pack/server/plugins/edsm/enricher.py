"""ContextProvider enriching events with EDSM galactic (and optional CMDR) data."""

from __future__ import annotations

from typing import Any

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import ContextProvider
from edbridge.core.schema import LocationTrait, TraitSet

from .client import EdsmClient


def _extract_system_name(event: InternalEvent) -> str:
    loc = event.traits.get("location") if isinstance(event.traits, dict) else None
    if isinstance(loc, dict) and loc.get("parent_name"):
        return str(loc["parent_name"]).strip()
    data = event.data if isinstance(event.data, dict) else {}
    for key in ("StarSystem", "systemName", "system", "starsystemName"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    proj = data.get("project")
    if isinstance(proj, dict) and proj.get("systemName"):
        return str(proj["systemName"]).strip()
    session = event.context.get("session") if isinstance(event.context, dict) else None
    if isinstance(session, dict) and session.get("StarSystem"):
        return str(session["StarSystem"]).strip()
    if isinstance(loc, dict) and loc.get("name"):
        return str(loc["name"]).strip()
    return ""


def _extract_commander_name(event: InternalEvent, default_cmdr: str) -> str:
    actor = event.traits.get("actor") if isinstance(event.traits, dict) else None
    if isinstance(actor, dict) and actor.get("name"):
        return str(actor["name"]).strip()
    data = event.data if isinstance(event.data, dict) else {}
    for key in ("commanderName", "cmdr", "Commander"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return default_cmdr.strip()


class EdsmEnricher(ContextProvider):
    """Attaches ``event.context['edsm']`` with galactic system info and optional CMDR stats."""

    def __init__(self, client: EdsmClient, settings: dict[str, Any] | None = None) -> None:
        self._client = client
        self._settings = settings or {}

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        system_name = _extract_system_name(event)
        cmdr = _extract_commander_name(event, self._client.commander_name)

        cmdr_bundle: dict[str, Any] | None = None
        if self._client.api_key and cmdr:
            cmdr_bundle = await self._client.get_commander_bundle(cmdr)
            if not system_name and isinstance(cmdr_bundle, dict):
                pos = cmdr_bundle.get("position") or {}
                if pos.get("system"):
                    system_name = str(pos["system"]).strip()

        sys_bundle: dict[str, Any] | None = None
        if system_name:
            sys_bundle = await self._client.get_system_bundle(
                system_name,
                include_factions=bool(self._settings.get("include_factions", True)),
                include_stations=bool(self._settings.get("include_stations", True)),
                include_bodies=bool(self._settings.get("include_bodies", False)),
                include_traffic=bool(self._settings.get("include_traffic", True)),
            )

        if sys_bundle is None and cmdr_bundle is None:
            return event

        payload: dict[str, Any] = dict(sys_bundle or {})
        if cmdr_bundle is not None:
            payload["commander"] = cmdr_bundle
        event.context["edsm"] = payload

        # Enrich Core LocationTrait coordinates / id64 if available
        if sys_bundle is not None:
            coords_obj = sys_bundle.get("coords")
            coords_list = (
                [float(coords_obj["x"]), float(coords_obj["y"]), float(coords_obj["z"])]
                if isinstance(coords_obj, dict)
                and all(k in coords_obj for k in ("x", "y", "z"))
                else None
            )
            existing = TraitSet.model_validate(event.traits or {})
            merged = existing.model_dump()
            if existing.location is None:
                merged["location"] = LocationTrait(
                    id=str(sys_bundle.get("id64") or sys_bundle.get("id") or ""),
                    name=str(sys_bundle.get("name") or system_name),
                    parent_name=str(sys_bundle.get("name") or system_name),
                    coordinates=coords_list,
                    external_ids={
                        "ed_system_address": sys_bundle.get("id64"),
                        "edsm_system_id": sys_bundle.get("id"),
                    },
                ).model_dump()
            else:
                loc_dict = dict(merged["location"])
                if not loc_dict.get("coordinates") and coords_list is not None:
                    loc_dict["coordinates"] = coords_list
                ext = dict(loc_dict.get("external_ids") or {})
                if sys_bundle.get("id64") and not ext.get("ed_system_address"):
                    ext["ed_system_address"] = sys_bundle["id64"]
                if sys_bundle.get("id"):
                    ext["edsm_system_id"] = sys_bundle["id"]
                loc_dict["external_ids"] = ext
                merged["location"] = loc_dict
            event.traits = TraitSet.model_validate(merged).to_dict()

        return event
