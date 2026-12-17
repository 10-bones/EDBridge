"""Per-target Elite Dangerous Commander/System/Station session state tracker."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


def normalize_commodity(name: str) -> str:
    """Normalize an ED journal commodity identifier to lowercase key."""
    cleaned = name.strip().lower()
    if cleaned.startswith("$"):
        cleaned = cleaned[1:]
    if cleaned.endswith("_name;"):
        cleaned = cleaned[:-6]
    elif cleaned.endswith(";"):
        cleaned = cleaned[:-1]
    return cleaned.replace(" ", "").replace("_", "")


@dataclass
class CommanderSession:
    Commander: str | None = None
    FID: str | None = None
    SystemName: str | None = None
    SystemAddress: int | None = None
    StationName: str | None = None
    MarketID: int | None = None
    Ship: str | None = None
    Online: bool = False

    def snapshot(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


class SessionStateTracker:
    """Maintains lightweight session state per target_id."""

    def __init__(self) -> None:
        self._sessions: dict[str, CommanderSession] = {}

    def get(self, target_id: str) -> CommanderSession:
        if target_id not in self._sessions:
            self._sessions[target_id] = CommanderSession()
        return self._sessions[target_id]

    def update_from_journal(self, target_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        s = self.get(target_id)
        ev = str(entry.get("event", ""))
        if ev == "Commander":
            s.Commander = entry.get("Name") or s.Commander
            s.FID = entry.get("FID") or s.FID
            s.Online = True
        elif ev == "LoadGame":
            s.Commander = entry.get("Commander") or s.Commander
            s.FID = entry.get("FID") or s.FID
            s.Ship = entry.get("Ship") or s.Ship
            s.Online = True
        elif ev in ("Location", "FSDJump", "CarrierJump"):
            s.SystemName = entry.get("StarSystem") or s.SystemName
            if entry.get("SystemAddress") is not None:
                s.SystemAddress = int(entry["SystemAddress"])
            if ev == "Location" and entry.get("Docked"):
                s.StationName = entry.get("StationName") or s.StationName
                if entry.get("MarketID") is not None:
                    s.MarketID = int(entry["MarketID"])
            elif ev == "FSDJump":
                s.StationName = None
                s.MarketID = None
        elif ev == "Docked":
            s.StationName = entry.get("StationName") or s.StationName
            if entry.get("MarketID") is not None:
                s.MarketID = int(entry["MarketID"])
            if entry.get("StarSystem"):
                s.SystemName = entry["StarSystem"]
            if entry.get("SystemAddress") is not None:
                s.SystemAddress = int(entry["SystemAddress"])
        elif ev == "Undocked":
            s.StationName = None
            s.MarketID = None
        elif ev == "StartUp":
            s.Online = True
        elif ev in ("Shutdown", "ShutDown"):
            s.Online = False
        return s.snapshot()

    def update_from_edmc_state(
        self,
        target_id: str,
        *,
        cmdr: str | None = None,
        fid: str | None = None,
        system: str | None = None,
        station: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        s = self.get(target_id)
        if cmdr:
            s.Commander = cmdr
        if fid:
            s.FID = fid
        if system:
            s.SystemName = system
        if station is not None:
            s.StationName = station or None
        if state:
            if state.get("FID"):
                s.FID = str(state["FID"])
            if state.get("SystemName"):
                s.SystemName = str(state["SystemName"])
            if state.get("SystemAddress") is not None:
                s.SystemAddress = int(state["SystemAddress"])
            if state.get("StationName") is not None:
                s.StationName = state["StationName"] or None
            if state.get("MarketID") is not None:
                s.MarketID = int(state["MarketID"])
            if state.get("ShipType"):
                s.Ship = str(state["ShipType"])
        return s.snapshot()
