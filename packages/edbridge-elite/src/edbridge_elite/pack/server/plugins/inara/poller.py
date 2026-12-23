"""TargetPoller for Inara commander profiles and community goals."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import TargetPoller
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.schema import ActorTrait, SourceRecord, TraitSet
from edbridge.core.targets import Target

from .client import InaraClient


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


class InaraPoller(TargetPoller):
    """Polls ``inara.cmdr`` and ``inara.community_goals`` registered targets."""

    def __init__(self, ctx: PluginContext, client: InaraClient) -> None:
        self._ctx = ctx
        self._client = client

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        if target.plugin == "inara.cmdr":
            cmdr = str(target.settings.get("cmdr") or self._client.commander_name or "").strip()
            profile = await self._client.get_commander_profile(cmdr, force=force)
            if profile is None:
                return []
            state_key = f"inara:cmdr:{target.target_id}"
            sig = _digest(profile)
            if not force and self._ctx.guard.has(Permission.STATE_READ):
                prev = await self._ctx.state.get(state_key)
                if prev == sig:
                    return []
            if self._ctx.guard.has(Permission.STATE_WRITE):
                await self._ctx.state.set(state_key, sig)
            traits = TraitSet(
                actor=ActorTrait(
                    id=str(profile.get("userID") or ""),
                    name=str(profile.get("commanderName") or cmdr or "Unknown"),
                    kind="commander",
                    external_ids={"inara_user_id": profile.get("userID")},
                )
            )
            record = SourceRecord(
                type_id="inara.commander.profile",
                source_type="inara",
                source_id="inara",
                target_id=target.target_id,
                traits=traits,
                data=profile,
                raw=profile.get("profile"),
            )
            return [
                record.to_event(
                    trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                    extends="core.record",
                )
            ]

        if target.plugin == "inara.community_goals":
            goals = await self._client.get_community_goals(force=force)
            state_key = f"inara:cg:{target.target_id}"
            sig = _digest(goals)
            if not force and self._ctx.guard.has(Permission.STATE_READ):
                prev = await self._ctx.state.get(state_key)
                if prev == sig:
                    return []
            if self._ctx.guard.has(Permission.STATE_WRITE):
                await self._ctx.state.set(state_key, sig)
            active = [g for g in goals if isinstance(g, dict) and not g.get("isCompleted")]
            data = {"count": len(goals), "activeCount": len(active), "goals": goals}
            record = SourceRecord(
                type_id="inara.community_goals.snapshot",
                source_type="inara",
                source_id="inara",
                target_id=target.target_id,
                data=data,
            )
            return [
                record.to_event(
                    trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                    extends="core.record",
                )
            ]

        return []
