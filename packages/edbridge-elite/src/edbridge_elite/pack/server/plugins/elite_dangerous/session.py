"""Per-source Elite Dangerous live session state tracker and ContextProvider enricher."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import ContextProvider

from .status import normalize_status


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
    """Rich, continuously updated live state modeled from ED journals & companion JSON."""

    Commander: str | None = None
    FID: str | None = None
    SystemName: str | None = None
    SystemAddress: int | None = None
    StarPos: list[float] | None = None
    StationName: str | None = None
    StationType: str | None = None
    MarketID: int | None = None
    BodyName: str | None = None
    BodyType: str | None = None
    Online: bool = False
    GameMode: str | None = None
    Group: str | None = None
    Credits: int | None = None
    Loan: int | None = None

    # Active ship & loadout
    Ship: str | None = None
    ShipName: str | None = None
    ShipIdent: str | None = None
    ShipID: int | None = None
    HullValue: int | None = None
    ModulesValue: int | None = None
    Rebuy: int | None = None
    CargoCapacity: int | None = None
    UnladenMass: float | None = None
    MaxJumpRange: float | None = None
    FuelCapacity: dict[str, Any] | None = None

    # Live inventories & tracking
    Cargo: list[dict[str, Any]] = field(default_factory=list)
    CargoCount: int = 0
    Missions: list[dict[str, Any]] = field(default_factory=list)
    NavRoute: list[dict[str, Any]] = field(default_factory=list)
    NavDestination: str | None = None
    NavJumpsRemaining: int = 0
    Ranks: dict[str, int] = field(default_factory=dict)
    RankProgress: dict[str, int] = field(default_factory=dict)
    Reputation: dict[str, float] = field(default_factory=dict)
    MaterialCounts: dict[str, int] = field(default_factory=dict)
    Carrier: dict[str, Any] | None = None
    LastMarket: dict[str, Any] | None = None
    Status: dict[str, Any] | None = None

    def snapshot(self) -> dict[str, Any]:
        raw = asdict(self)
        out: dict[str, Any] = {}
        for k, v in raw.items():
            if v is None:
                continue
            if isinstance(v, (list, dict)) and not v:
                continue
            out[k] = v
        out["Online"] = self.Online
        if self.CargoCount:
            out["CargoCount"] = self.CargoCount
        if self.NavJumpsRemaining:
            out["NavJumpsRemaining"] = self.NavJumpsRemaining
        return out


class SessionStateTracker:
    """Maintains rich live session state per data source (target_id)."""

    def __init__(self) -> None:
        self._sessions: dict[str, CommanderSession] = {}

    def get(self, target_id: str) -> CommanderSession:
        if target_id not in self._sessions:
            self._sessions[target_id] = CommanderSession()
        return self._sessions[target_id]

    def find_snapshot(
        self,
        *,
        target_id: str | None = None,
        commander: str | None = None,
        strict_target: bool = False,
        allowed_targets: set[str] | None = None,
    ) -> dict[str, Any] | None:
        if target_id:
            if allowed_targets is not None and target_id not in allowed_targets:
                return None
            if target_id in self._sessions:
                return self._sessions[target_id].snapshot()
            # Never fall back to another target's session when an explicit target_id was supplied
            return None
        if strict_target:
            return None
        pool = (
            {tid: s for tid, s in self._sessions.items() if tid in allowed_targets}
            if allowed_targets is not None
            else self._sessions
        )
        if commander:
            want = commander.strip().lower()
            for sess in pool.values():
                if sess.Commander and sess.Commander.strip().lower() == want:
                    return sess.snapshot()
        if len(pool) == 1:
            return next(iter(pool.values())).snapshot()
        return None

    def find_snapshot_for_targets(self, allowed_targets: set[str]) -> dict[str, Any] | None:
        """Return a session snapshot strictly restricted to ``allowed_targets`` (no fallback)."""
        if not allowed_targets:
            return None
        matches = [
            sess
            for tid, sess in self._sessions.items()
            if tid in allowed_targets
        ]
        if not matches:
            return None
        # Prefer an online session or the most recently active one among authorized targets
        matches.sort(key=lambda s: (bool(s.Online), str(s.LastEventAt or "")), reverse=True)
        return matches[0].snapshot()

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
            s.ShipName = entry.get("ShipName") or s.ShipName
            s.ShipIdent = entry.get("ShipIdent") or s.ShipIdent
            if entry.get("ShipID") is not None:
                s.ShipID = int(entry["ShipID"])
            if entry.get("Credits") is not None:
                s.Credits = int(entry["Credits"])
            if entry.get("Loan") is not None:
                s.Loan = int(entry["Loan"])
            s.GameMode = entry.get("GameMode") or s.GameMode
            s.Group = entry.get("Group") or s.Group
            s.Online = True
        elif ev == "Loadout":
            s.Ship = entry.get("Ship") or s.Ship
            s.ShipName = entry.get("ShipName") or s.ShipName
            s.ShipIdent = entry.get("ShipIdent") or s.ShipIdent
            if entry.get("ShipID") is not None:
                s.ShipID = int(entry["ShipID"])
            for k in ("HullValue", "ModulesValue", "Rebuy", "CargoCapacity"):
                if entry.get(k) is not None:
                    setattr(s, k, int(entry[k]))
            for k in ("UnladenMass", "MaxJumpRange"):
                if entry.get(k) is not None:
                    setattr(s, k, float(entry[k]))
            if isinstance(entry.get("FuelCapacity"), dict):
                s.FuelCapacity = entry["FuelCapacity"]
        elif ev == "ShipyardSwap":
            s.Ship = entry.get("ShipType") or s.Ship
            if entry.get("ShipID") is not None:
                s.ShipID = int(entry["ShipID"])
        elif ev in ("Location", "FSDJump", "CarrierJump"):
            s.SystemName = entry.get("StarSystem") or s.SystemName
            if entry.get("SystemAddress") is not None:
                s.SystemAddress = int(entry["SystemAddress"])
            if isinstance(entry.get("StarPos"), list):
                s.StarPos = [float(x) for x in entry["StarPos"][:3]]
            if entry.get("Body"):
                s.BodyName = str(entry["Body"])
            if entry.get("BodyType"):
                s.BodyType = str(entry["BodyType"])
            if ev == "Location" and entry.get("Docked"):
                s.StationName = entry.get("StationName") or s.StationName
                s.StationType = entry.get("StationType") or s.StationType
                if entry.get("MarketID") is not None:
                    s.MarketID = int(entry["MarketID"])
            elif ev == "FSDJump":
                s.StationName = None
                s.StationType = None
                s.MarketID = None
        elif ev in ("SupercruiseExit", "ApproachBody", "Touchdown", "Liftoff"):
            if entry.get("Body"):
                s.BodyName = str(entry["Body"])
            if entry.get("BodyType"):
                s.BodyType = str(entry["BodyType"])
        elif ev == "Docked":
            s.StationName = entry.get("StationName") or s.StationName
            s.StationType = entry.get("StationType") or s.StationType
            if entry.get("MarketID") is not None:
                s.MarketID = int(entry["MarketID"])
            if entry.get("StarSystem"):
                s.SystemName = entry["StarSystem"]
            if entry.get("SystemAddress") is not None:
                s.SystemAddress = int(entry["SystemAddress"])
        elif ev == "Undocked":
            s.StationName = None
            s.StationType = None
            s.MarketID = None
        elif ev == "Rank":
            for k in (
                "Combat",
                "Trade",
                "Explore",
                "Soldier",
                "Exobiologist",
                "Empire",
                "Federation",
                "CQC",
            ):
                if entry.get(k) is not None:
                    s.Ranks[k.lower()] = int(entry[k])
        elif ev == "Progress":
            for k in (
                "Combat",
                "Trade",
                "Explore",
                "Soldier",
                "Exobiologist",
                "Empire",
                "Federation",
                "CQC",
            ):
                if entry.get(k) is not None:
                    s.RankProgress[k.lower()] = int(entry[k])
        elif ev == "Reputation":
            for k in ("Empire", "Federation", "Independent", "Alliance"):
                if entry.get(k) is not None:
                    s.Reputation[k.lower()] = round(float(entry[k]), 1)
        elif ev == "Missions" and isinstance(entry.get("Active"), list):
            s.Missions = [dict(m) for m in entry["Active"] if isinstance(m, dict)]
        elif ev == "MissionAccepted":
            mid = entry.get("MissionID")
            s.Missions = [m for m in s.Missions if m.get("MissionID") != mid]
            s.Missions.append(
                {
                    "MissionID": mid,
                    "Name": entry.get("LocalisedName") or entry.get("Name"),
                    "Faction": entry.get("Faction"),
                    "DestinationSystem": entry.get("DestinationSystem"),
                    "DestinationStation": entry.get("DestinationStation"),
                    "Reward": entry.get("Reward"),
                    "Expiry": entry.get("Expiry"),
                    "Wing": bool(entry.get("Wing", False)),
                }
            )
        elif ev in ("MissionCompleted", "MissionAbandoned", "MissionFailed"):
            mid = entry.get("MissionID")
            s.Missions = [m for m in s.Missions if m.get("MissionID") != mid]
            if ev == "MissionCompleted" and entry.get("Reward") and s.Credits is not None:
                s.Credits += int(entry["Reward"])
        elif ev == "Materials":
            for cat in ("Raw", "Manufactured", "Encoded"):
                lst = entry.get(cat)
                if isinstance(lst, list):
                    s.MaterialCounts[cat.lower()] = sum(
                        int(i.get("Count", 0)) for i in lst if isinstance(i, dict)
                    )
        elif ev == "CarrierStats":
            s.Carrier = {
                "carrierID": entry.get("CarrierID"),
                "callsign": entry.get("Callsign"),
                "name": entry.get("Name"),
                "fuelLevel": entry.get("FuelLevel"),
                "jumpRangeCurr": entry.get("JumpRangeCurr"),
                "jumpRangeMax": entry.get("JumpRangeMax"),
                "balance": (entry.get("Finance") or {}).get("CarrierBalance"),
                "reserveBalance": (entry.get("Finance") or {}).get("ReserveBalance"),
                "spaceUsage": entry.get("SpaceUsage"),
                "dockingAccess": entry.get("DockingAccess"),
            }
        elif ev == "CarrierDepositFuel" and entry.get("Total") is not None:
            s.Carrier = dict(s.Carrier or {})
            s.Carrier["fuelLevel"] = int(entry["Total"])
        elif ev == "CarrierJumpRequest":
            s.Carrier = dict(s.Carrier or {})
            s.Carrier["pendingJumpSystem"] = entry.get("SystemName")
            s.Carrier["pendingJumpDeparture"] = entry.get("DepartureTime")
        elif ev == "StartUp":
            s.Online = True
        elif ev in ("Shutdown", "ShutDown"):
            s.Online = False
        return s.snapshot()

    def update_from_companion(
        self, target_id: str, kind: str, raw: dict[str, Any]
    ) -> dict[str, Any]:
        """Update session state from Status.json, Cargo.json, NavRoute.json, or Market.json."""
        s = self.get(target_id)
        if kind == "Status":
            norm = normalize_status(raw)
            s.Status = norm
            if norm.get("balance") is not None:
                s.Credits = int(norm["balance"])
            if norm.get("bodyName"):
                s.BodyName = str(norm["bodyName"])
        elif kind == "Cargo":
            inv = raw.get("Inventory")
            if isinstance(inv, list):
                items = [
                    {
                        "name": normalize_commodity(str(i.get("Name", ""))),
                        "label": str(i.get("Name_Localised") or i.get("Name") or ""),
                        "count": int(i.get("Count", 0)),
                        "stolen": int(i.get("Stolen", 0)),
                    }
                    for i in inv
                    if isinstance(i, dict) and int(i.get("Count", 0)) > 0
                ]
                s.Cargo = items
                s.CargoCount = sum(i["count"] for i in items)
        elif kind == "NavRoute":
            route = raw.get("Route")
            if isinstance(route, list):
                s.NavRoute = [dict(r) for r in route if isinstance(r, dict)]
                s.NavDestination = (
                    str(route[-1].get("StarSystem"))
                    if route and isinstance(route[-1], dict) and route[-1].get("StarSystem")
                    else None
                )
                s.NavJumpsRemaining = max(0, len(route) - 1)
        elif kind == "Market":
            items = raw.get("Items")
            s.LastMarket = {
                "marketId": raw.get("MarketID"),
                "stationName": raw.get("StationName"),
                "starSystem": raw.get("StarSystem"),
                "itemCount": len(items) if isinstance(items, list) else 0,
                "timestamp": raw.get("timestamp"),
            }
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


class EdSessionEnricher(ContextProvider):
    """Attaches live ``event.context['ed_session']`` (ship, cargo, status, missions, route)."""

    def __init__(self, sessions: SessionStateTracker) -> None:
        self._sessions = sessions

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        actor = event.traits.get("actor") if isinstance(event.traits, dict) else None
        cmdr = actor.get("name") if isinstance(actor, dict) else None
        strict_target = bool(
            isinstance(event.metadata, dict) and event.metadata.get("_strict_target_scope")
        )
        raw_allowed = (
            event.metadata.get("_allowed_targets")
            if isinstance(event.metadata, dict)
            else None
        )
        allowed_targets = (
            {str(t) for t in raw_allowed}
            if isinstance(raw_allowed, (set, list, tuple, frozenset))
            else None
        )
        snap = self._sessions.find_snapshot(
            target_id=event.target_id,
            commander=cmdr,
            strict_target=strict_target,
            allowed_targets=allowed_targets,
        )
        if snap is not None:
            event.context["ed_session"] = snap
        return event


def entry_to_traits(session_snap: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Build portable Core Traits dict from an ED session snapshot and journal entry."""
    from edbridge.core.schema import (
        ActorTrait,
        InventoryTrait,
        LocationTrait,
        QuantityTrait,
        StatusTrait,
        TraitSet,
    )

    actor = None
    cmdr = session_snap.get("Commander") or entry.get("Commander") or entry.get("Name")
    if cmdr:
        actor = ActorTrait(
            id=str(session_snap.get("FID", "")),
            name=str(cmdr),
            kind="commander",
            external_ids={"ed_fid": session_snap.get("FID")},
        )

    location = None
    sys_name = session_snap.get("SystemName") or entry.get("StarSystem")
    sys_addr = session_snap.get("SystemAddress") or entry.get("SystemAddress")
    stn_name = session_snap.get("StationName") or entry.get("StationName")
    market_id = session_snap.get("MarketID") or entry.get("MarketID")
    coords = entry.get("StarPos") or session_snap.get("StarPos")
    if sys_name or stn_name or market_id:
        location = LocationTrait(
            id=str(market_id or sys_addr or ""),
            name=str(stn_name or sys_name or ""),
            parent_id=str(sys_addr) if sys_addr else None,
            parent_name=str(sys_name) if sys_name else None,
            coordinates=[float(x) for x in coords[:3]] if isinstance(coords, list) else None,
            external_ids={"ed_system_address": sys_addr, "ed_market_id": market_id},
        )

    inventory = None
    if isinstance(entry.get("Contributions"), list):
        items = [
            QuantityTrait(
                key=normalize_commodity(str(c.get("Name", ""))),
                label=str(c.get("Name_Localised") or c.get("Name") or "cargo"),
                value=int(c.get("Amount", 0)),
                unit="t",
            )
            for c in entry["Contributions"]
            if int(c.get("Amount", 0)) > 0
        ]
        inventory = InventoryTrait(items=items, unit="t")
    elif entry.get("event") in ("MarketBuy", "MarketSell", "CollectCargo", "EjectCargo"):
        raw_t = entry.get("Type")
        cnt = int(entry.get("Count") or 1)
        if raw_t and cnt > 0:
            inventory = InventoryTrait(
                items=[
                    QuantityTrait(
                        key=normalize_commodity(str(raw_t)),
                        label=str(entry.get("Type_Localised") or raw_t),
                        value=cnt,
                        unit="t",
                    )
                ],
                unit="t",
            )
    elif isinstance(entry.get("Inventory"), list):
        items = [
            QuantityTrait(
                key=normalize_commodity(str(c.get("Name", ""))),
                label=str(c.get("Name_Localised") or c.get("Name") or "cargo"),
                value=int(c.get("Count", 0)),
                unit="t",
            )
            for c in entry["Inventory"]
            if isinstance(c, dict) and int(c.get("Count", 0)) > 0
        ]
        inventory = InventoryTrait(items=items, unit="t")

    status = None
    ev_name = str(entry.get("event", ""))
    if ev_name in ("StartUp", "Commander", "LoadGame"):
        status = StatusTrait(state="online")
    elif ev_name in ("Shutdown", "ShutDown"):
        status = StatusTrait(state="offline")
    elif ev_name == "Docked":
        status = StatusTrait(state="docked", message=str(stn_name or ""))
    elif ev_name == "Undocked":
        status = StatusTrait(state="undocked")
    elif ev_name in ("FSDJump", "SupercruiseEntry"):
        status = StatusTrait(state="supercruise", message=str(sys_name or ""))
    elif ev_name == "Touchdown":
        status = StatusTrait(state="landed", message=str(entry.get("Body") or ""))
    elif ev_name == "Liftoff":
        status = StatusTrait(state="normal_space")

    return TraitSet(actor=actor, location=location, inventory=inventory, status=status).to_dict()
