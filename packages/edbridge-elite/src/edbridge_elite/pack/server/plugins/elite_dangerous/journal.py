"""Local Elite Dangerous Journal.*.log & companion JSON watcher with SQLite checkpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.interfaces import TargetPoller
from edbridge.core.permissions import PluginContext
from edbridge.core.targets import Target

from .session import SessionStateTracker, entry_to_traits
from .status import normalize_status, status_signature

logger = logging.getLogger(__name__)

EVENT_PRESETS: dict[str, list[str]] = {
    "colonisation": [
        "ColonisationContribution",
        "ColonisationConstructionDepot",
        "ColonisationBeaconDeployed",
        "ColonisationSystemClaim",
        "ColonisationSystemClaimRelease",
    ],
    "travel": [
        "Location",
        "FSDJump",
        "StartJump",
        "SupercruiseEntry",
        "SupercruiseExit",
        "ApproachBody",
        "LeaveBody",
        "Touchdown",
        "Liftoff",
        "NavRoute",
        "NavRouteClear",
    ],
    "docking_market": [
        "Docked",
        "Undocked",
        "DockingGranted",
        "MarketBuy",
        "MarketSell",
        "Cargo",
        "CollectCargo",
        "EjectCargo",
        "RefuelAll",
        "RepairAll",
    ],
    "combat": [
        "Bounty",
        "FactionKillBond",
        "ShipTargeted",
        "UnderAttack",
        "Interdicted",
        "Interdiction",
        "EscapeInterdiction",
        "Died",
        "Resurrect",
        "ShieldState",
        "HullDamage",
        "RedeemVoucher",
    ],
    "exploration": [
        "Scan",
        "FSSDiscoveryScan",
        "FSSAllBodiesFound",
        "FSSSignalDiscovered",
        "SAAScanComplete",
        "SAASignalsFound",
        "ScanOrganic",
        "CodexEntry",
        "SellExplorationData",
        "MultiSellExplorationData",
        "SellOrganicData",
    ],
    "missions": [
        "Missions",
        "MissionAccepted",
        "MissionCompleted",
        "MissionRedirected",
        "MissionAbandoned",
        "MissionFailed",
    ],
    "carrier": [
        "CarrierStats",
        "CarrierJump",
        "CarrierJumpRequest",
        "CarrierJumpCancelled",
        "CarrierDepositFuel",
        "CarrierBankTransfer",
        "CarrierTradeOrder",
        "CarrierBuy",
    ],
    "odyssey": [
        "Disembark",
        "Embark",
        "DropShipDeploy",
        "Backpack",
        "CollectItems",
        "DropItems",
        "UseConsumable",
    ],
    "ship_engineering": [
        "LoadGame",
        "Loadout",
        "ShipyardSwap",
        "ShipyardBuy",
        "EngineerCraft",
        "MaterialCollected",
        "MaterialDiscarded",
        "Synthesis",
        "Promotion",
        "Rank",
    ],
}

_DEFAULT_PRESETS = ["colonisation", "travel", "docking_market"]

COMPANION_FILES: list[tuple[str, str, str]] = [
    ("Status.json", "Status", "ed.status.changed"),
    ("Cargo.json", "Cargo", "ed.cargo.updated"),
    ("NavRoute.json", "NavRoute", "ed.navroute.updated"),
    ("Market.json", "Market", "ed.market.updated"),
    ("FCMaterials.json", "FCMaterials", "ed.fcmaterials.updated"),
    ("ShipLocker.json", "ShipLocker", "ed.shiplocker.updated"),
    ("Backpack.json", "Backpack", "ed.backpack.updated"),
]


def expand_event_allowlist(target: Target) -> set[str] | None:
    """Return the set of allowed journal event names, or ``None`` to emit all events."""
    if target.settings.get("emit_all_events"):
        return None
    raw_events = target.settings.get("events")
    if isinstance(raw_events, list) and "*" in raw_events:
        return None
    presets = target.settings.get("event_presets")
    if presets is None and raw_events is None:
        presets = _DEFAULT_PRESETS
    allowed: set[str] = set()
    if isinstance(presets, list):
        for p in presets:
            key = str(p).strip().lower()
            if key == "all" or key == "*":
                return None
            allowed.update(EVENT_PRESETS.get(key, []))
    if isinstance(raw_events, list):
        for ev in raw_events:
            name = str(ev).strip()
            if name:
                allowed.add(name)
    return allowed or None


def _find_latest_journal(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    files = sorted(directory.glob("Journal.*.log"))
    return files[-1] if files else None


def _read_lines_from(path: Path, offset: int) -> tuple[list[str], int]:
    size = path.stat().st_size
    if offset > size:
        offset = 0
    with path.open("rb") as fh:
        fh.seek(offset)
        raw = fh.read()
        new_offset = fh.tell()
    if not raw:
        return [], new_offset
    text = raw.decode("utf-8", errors="replace")
    last_nl = text.rfind("\n")
    if last_nl == -1:
        return [], offset
    complete = text[: last_nl + 1]
    consumed_bytes = len(complete.encode("utf-8"))
    return complete.splitlines(), offset + consumed_bytes


def _read_json_retry(
    path: Path, *, retries: int = 3, delay: float = 0.025
) -> dict[str, Any] | None:
    """Read a companion JSON file with brief retries for concurrent ED overwrites."""
    for attempt in range(retries):
        try:
            raw = path.read_text(encoding="utf-8")
            if not raw.strip():
                raise json.JSONDecodeError("empty", raw, 0)
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            if attempt + 1 < retries:
                time.sleep(delay)
    return None


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class JournalWatcher:
    """Watches a local ED journal folder (Journal.*.log + companion JSON files)."""

    def __init__(self, ctx: PluginContext, sessions: SessionStateTracker) -> None:
        self._ctx = ctx
        self._sessions = sessions
        self._companion_sigs: dict[tuple[str, str], tuple[int, int]] = {}
        self._status_sigs: dict[str, tuple[Any, ...]] = {}

    async def poll_target(self, target: Target) -> int:
        raw_path = str(target.settings.get("path", "")).strip()
        if not raw_path:
            return 0
        directory = Path(raw_path)
        latest = await asyncio.to_thread(_find_latest_journal, directory)
        emitted = 0

        if latest is not None:
            cp_key = f"journal_cp:{target.target_id}"
            cp: dict[str, Any] | None = await self._ctx.state.get(cp_key)
            start_at_end = bool(target.settings.get("start_at_end", True))

            if cp is None:
                if start_at_end:
                    lines, end_offset = await asyncio.to_thread(_read_lines_from, latest, 0)
                    for line in lines:
                        self._seed_line(target.target_id, line)
                    await self._ctx.state.set(cp_key, {"file": latest.name, "offset": end_offset})
                    if bool(target.settings.get("watch_companions", True)):
                        await self._seed_companions(target.target_id, directory)
                    return 0
                offset = 0
            elif cp.get("file") != latest.name:
                prev = directory / str(cp["file"])
                if prev.is_file():
                    prev_lines, _ = await asyncio.to_thread(
                        _read_lines_from, prev, int(cp.get("offset", 0))
                    )
                    emitted += await self._process_lines(target, prev_lines)
                offset = 0
            else:
                offset = int(cp.get("offset", 0))

            lines, new_offset = await asyncio.to_thread(_read_lines_from, latest, offset)
            emitted += await self._process_lines(target, lines)
            if cp is None or cp.get("file") != latest.name or new_offset != offset:
                await self._ctx.state.set(cp_key, {"file": latest.name, "offset": new_offset})

        if bool(target.settings.get("watch_companions", True)):
            emitted += await self._poll_companions(target, directory)
        return emitted

    async def _seed_companions(self, target_id: str, directory: Path) -> None:
        for fname, kind, _ in COMPANION_FILES:
            fpath = directory / fname
            sig = await asyncio.to_thread(_stat_sig, fpath)
            if sig is None:
                continue
            self._companion_sigs[(target_id, fname)] = sig
            data = await asyncio.to_thread(_read_json_retry, fpath)
            if data is not None:
                self._sessions.update_from_companion(target_id, kind, data)
                if kind == "Status":
                    self._status_sigs[target_id] = status_signature(normalize_status(data))

    async def _poll_companions(self, target: Target, directory: Path) -> int:
        emitted = 0
        for fname, kind, event_type in COMPANION_FILES:
            fpath = directory / fname
            sig = await asyncio.to_thread(_stat_sig, fpath)
            if sig is None:
                continue
            key = (target.target_id, fname)
            if self._companion_sigs.get(key) == sig:
                continue
            self._companion_sigs[key] = sig
            data = await asyncio.to_thread(_read_json_retry, fpath)
            if data is None:
                continue
            session_snap = self._sessions.update_from_companion(target.target_id, kind, data)

            payload = data
            if kind == "Status":
                norm = normalize_status(data)
                new_ssig = status_signature(norm)
                if self._status_sigs.get(target.target_id) == new_ssig:
                    continue
                self._status_sigs[target.target_id] = new_ssig
                payload = norm

            event = InternalEvent(
                event_type=event_type,
                source_id="elite_dangerous.journal",
                target_id=target.target_id,
                trigger_mode=TriggerMode.EVENT_DRIVEN,
                traits=entry_to_traits(session_snap, data),
                data=payload,
                context={"session": session_snap},
                raw=data,
            )
            await self._ctx.bus.publish(event)
            emitted += 1
        return emitted

    def _seed_line(self, target_id: str, line: str) -> None:
        try:
            entry = json.loads(line)
            if isinstance(entry, dict):
                self._sessions.update_from_journal(target_id, entry)
        except json.JSONDecodeError:
            pass

    async def _process_lines(self, target: Target, lines: list[str]) -> int:
        allowlist = expand_event_allowlist(target)
        emitted = 0
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            session_snap = self._sessions.update_from_journal(target.target_id, entry)
            ev_name = str(entry.get("event", ""))
            if allowlist is not None and ev_name not in allowlist:
                continue
            event = InternalEvent(
                event_type=f"ed.journal.{ev_name}",
                source_id="elite_dangerous.journal",
                target_id=target.target_id,
                trigger_mode=TriggerMode.EVENT_DRIVEN,
                traits=entry_to_traits(session_snap, entry),
                data=entry,
                context={"session": session_snap},
                raw=entry,
            )
            await self._ctx.bus.publish(event)
            emitted += 1
        return emitted

    async def replay_recent(
        self, directory: Path, *, target_id: str = "replay", limit: int = 20
    ) -> list[InternalEvent]:
        """Read the last ``limit`` journal entries without publishing them (for preview/testing)."""
        latest = await asyncio.to_thread(_find_latest_journal, directory)
        if latest is None:
            return []
        lines, _ = await asyncio.to_thread(_read_lines_from, latest, 0)
        temp_sessions = SessionStateTracker()
        parsed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            snap = temp_sessions.update_from_journal(target_id, entry)
            parsed.append((entry, snap))
        # Also read companion files into the final snapshot
        for fname, kind, _ in COMPANION_FILES:
            data = await asyncio.to_thread(_read_json_retry, directory / fname, retries=1)
            if data is not None:
                temp_sessions.update_from_companion(target_id, kind, data)
        final_snap = temp_sessions.get(target_id).snapshot()
        events: list[InternalEvent] = []
        for entry, snap in parsed[-max(1, min(limit, 200)) :]:
            ev_name = str(entry.get("event", "Unknown"))
            merged_snap = {**snap, **({} if ev_name != parsed[-1][0].get("event") else final_snap)}
            events.append(
                InternalEvent(
                    event_type=f"ed.journal.{ev_name}",
                    source_id="elite_dangerous.journal",
                    target_id=target_id,
                    trigger_mode=TriggerMode.MANUAL,
                    traits=entry_to_traits(merged_snap, entry),
                    data=entry,
                    context={"session": merged_snap},
                    raw=entry,
                )
            )
        return events


class JournalPoller(TargetPoller):
    """On-demand poller returning the live CommanderSession snapshot for a journal source."""

    def __init__(self, watcher: JournalWatcher, sessions: SessionStateTracker) -> None:
        self._watcher = watcher
        self._sessions = sessions

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        if target.plugin != "elite_dangerous.journal":
            return []
        await self._watcher.poll_target(target)
        snap = self._sessions.get(target.target_id).snapshot()
        if not snap:
            return []
        return [
            InternalEvent(
                event_type="ed.session.snapshot",
                source_id="elite_dangerous.journal",
                target_id=target.target_id,
                trigger_mode=TriggerMode.MANUAL if force else TriggerMode.TIMED,
                traits=entry_to_traits(snap, {"event": "Status"}),
                data=snap,
                context={"session": snap},
            )
        ]
