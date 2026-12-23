"""EventIngestor accepting realtime event batches from the EDMC companion plugin."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import EventIngestor
from edbridge.core.permissions import PluginContext
from edbridge.core.targets import Target

from .session import SessionStateTracker, entry_to_traits


def _stable_event_id(fid: str, entry: dict[str, Any]) -> str:
    raw = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{fid}|{raw}".encode()).hexdigest()


class EdmcEventIngestor(EventIngestor):
    """Validates, deduplicates, and normalizes batches sent by EDMC."""

    def __init__(self, ctx: PluginContext, sessions: SessionStateTracker) -> None:
        self._ctx = ctx
        self._sessions = sessions

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        proto = payload.get("protocol_version")
        if proto != 1:
            raise ValueError(f"Unsupported EDMC protocol_version: {proto!r}")

        cmdr_obj = payload.get("commander") or {}
        cmdr_name = str(cmdr_obj.get("name", "")).strip()
        cmdr_fid = str(cmdr_obj.get("fid", "")).strip()

        expected_cmdr = str(target.settings.get("cmdr", "")).strip()
        if expected_cmdr and cmdr_name and expected_cmdr.lower() != cmdr_name.lower():
            raise PermissionError(
                f"Commander '{cmdr_name}' does not match target '{target.target_id}'"
            )

        options = payload.get("options") or {}
        auto_record = bool(options.get("auto_record", False))
        auto_post = options.get("auto_post") is not False

        allowlist = set(target.settings.get("events", []))
        items = payload.get("events")
        if not isinstance(items, list):
            raise ValueError("'events' must be a list")

        accepted = 0
        duplicates = 0
        skipped = 0

        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            kind = str(item.get("kind", "journal"))
            entry = item.get("entry") if isinstance(item.get("entry"), dict) else {}
            state = item.get("state") if isinstance(item.get("state"), dict) else None
            system = item.get("system")
            station = item.get("station")

            event_id = str(item.get("event_id") or "").strip() or _stable_event_id(cmdr_fid, entry)
            if await self._ctx.state.is_event_seen(event_id):
                duplicates += 1
                continue

            session_snap = self._sessions.update_from_edmc_state(
                target.target_id,
                cmdr=cmdr_name or None,
                fid=cmdr_fid or None,
                system=str(system) if system else None,
                station=str(station) if station is not None else None,
                state=state,
            )

            if kind == "journal":
                session_snap = self._sessions.update_from_journal(target.target_id, entry)
                ev_name = str(entry.get("event", ""))
                if not ev_name:
                    skipped += 1
                    continue
                if (
                    allowlist
                    and ev_name not in allowlist
                    and ev_name
                    not in (
                        "StartUp",
                        "Shutdown",
                        "ShutDown",
                    )
                ):
                    skipped += 1
                    await self._ctx.state.mark_event_seen(event_id)
                    continue
                event_type = f"ed.journal.{ev_name}"
            elif kind == "dashboard":
                event_type = "ed.dashboard"
            elif kind == "capi_fleetcarrier":
                event_type = "ed.capi.fleetcarrier"
            else:
                skipped += 1
                continue

            event = InternalEvent(
                event_id=event_id,
                event_type=event_type,
                source_id="elite_dangerous.edmc",
                target_id=target.target_id,
                trigger_mode=TriggerMode.EVENT_DRIVEN,
                traits=entry_to_traits(session_snap, entry),
                data=entry,
                context={"session": session_snap},
                metadata={
                    "auto_record": auto_record,
                    "auto_post": auto_post,
                    "edmc_kind": kind,
                },
                raw=entry,
            )
            await self._ctx.state.mark_event_seen(event_id)
            await self._ctx.bus.publish(event)
            accepted += 1

        return {
            "ok": True,
            "target_id": target.target_id,
            "accepted": accepted,
            "duplicates": duplicates,
            "skipped": skipped,
        }
