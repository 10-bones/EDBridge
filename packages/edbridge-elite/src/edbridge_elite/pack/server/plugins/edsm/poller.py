"""TargetPoller for EDSM star systems and authenticated commander snapshots."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import TargetPoller
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.schema import ActorTrait, LocationTrait, SourceRecord, TraitSet
from edbridge.core.targets import Target

from .client import EdsmClient


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


class EdsmPoller(TargetPoller):
    """Polls ``edsm.system`` and ``edsm.cmdr`` registered targets."""

    def __init__(self, ctx: PluginContext, client: EdsmClient) -> None:
        self._ctx = ctx
        self._client = client

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        if target.plugin == "edsm.system":
            system_name = str(target.settings.get("system_name") or "").strip()
            if not system_name:
                return []
            bundle = await self._client.get_system_bundle(
                system_name,
                include_factions=bool(self._ctx.settings.get("include_factions", True)),
                include_stations=bool(self._ctx.settings.get("include_stations", True)),
                include_bodies=bool(self._ctx.settings.get("include_bodies", False)),
                include_traffic=bool(self._ctx.settings.get("include_traffic", True)),
                force=force,
            )
            if bundle is None:
                return []
            state_key = f"edsm:sys:{target.target_id}"
            sig = _digest(bundle)
            if not force and self._ctx.guard.has(Permission.STATE_READ):
                prev = await self._ctx.state.get(state_key)
                if prev == sig:
                    return []
            if self._ctx.guard.has(Permission.STATE_WRITE):
                await self._ctx.state.set(state_key, sig)

            coords_obj = bundle.get("coords")
            coords_list = (
                [float(coords_obj["x"]), float(coords_obj["y"]), float(coords_obj["z"])]
                if isinstance(coords_obj, dict)
                and all(k in coords_obj for k in ("x", "y", "z"))
                else None
            )
            traits = TraitSet(
                location=LocationTrait(
                    id=str(bundle.get("id64") or bundle.get("id") or ""),
                    name=str(bundle.get("name") or system_name),
                    parent_name=str(bundle.get("name") or system_name),
                    coordinates=coords_list,
                    external_ids={
                        "ed_system_address": bundle.get("id64"),
                        "edsm_system_id": bundle.get("id"),
                    },
                )
            )
            record = SourceRecord(
                type_id="edsm.system.snapshot",
                source_type="edsm",
                source_id="edsm",
                target_id=target.target_id,
                traits=traits,
                data=bundle,
            )
            return [
                record.to_event(
                    trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                    extends="core.record",
                )
            ]

        if target.plugin == "edsm.cmdr":
            cmdr = str(target.settings.get("cmdr") or self._client.commander_name or "").strip()
            if not cmdr:
                return []
            bundle = await self._client.get_commander_bundle(cmdr, force=force)
            if bundle is None:
                return []
            state_key = f"edsm:cmdr:{target.target_id}"
            sig = _digest(bundle)
            if not force and self._ctx.guard.has(Permission.STATE_READ):
                prev = await self._ctx.state.get(state_key)
                if prev == sig:
                    return []
            if self._ctx.guard.has(Permission.STATE_WRITE):
                await self._ctx.state.set(state_key, sig)

            pos = bundle.get("position") or {}
            coords_obj = pos.get("coordinates")
            coords_list = (
                [float(coords_obj["x"]), float(coords_obj["y"]), float(coords_obj["z"])]
                if isinstance(coords_obj, dict)
                and all(k in coords_obj for k in ("x", "y", "z"))
                else None
            )
            loc = (
                LocationTrait(
                    id=str(pos.get("systemId64") or ""),
                    name=str(pos.get("station") or pos.get("system") or ""),
                    parent_name=str(pos.get("system") or "") or None,
                    coordinates=coords_list,
                )
                if pos.get("system")
                else None
            )
            traits = TraitSet(
                actor=ActorTrait(name=cmdr, kind="commander"),
                location=loc,
            )
            record = SourceRecord(
                type_id="edsm.commander.snapshot",
                source_type="edsm",
                source_id="edsm",
                target_id=target.target_id,
                traits=traits,
                data=bundle,
            )
            return [
                record.to_event(
                    trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                    extends="core.record",
                )
            ]

        return []
