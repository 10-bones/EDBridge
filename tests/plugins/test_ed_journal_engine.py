"""Tests for the upgraded native Elite Dangerous realtime journal engine."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from edbridge_elite.pack.server.plugins.elite_dangerous.journal import (
    JournalPoller,
    JournalWatcher,
)
from edbridge_elite.pack.server.plugins.elite_dangerous.session import (
    EdSessionEnricher,
    SessionStateTracker,
)
from edbridge_elite.pack.server.plugins.elite_dangerous.status import (
    decode_status_flags,
    normalize_status,
    status_signature,
)

from edbridge.core.bus import EventBus
from edbridge.core.events import InternalEvent
from edbridge.core.permissions import (
    Permission,
    PermissionGuard,
    PluginContext,
    ScopedEventBus,
    ScopedState,
    ScopedTimers,
)
from edbridge.core.state import StateStore
from edbridge.core.targets import Target, TargetRegistry
from edbridge.core.timers import TimerService


def test_status_flag_decoding_and_signature() -> None:
    # Bit 0 = docked, Bit 3 = shields_up, Bit 4 = supercruise; Flags2 bit 0 = on_foot
    flags = (1 << 0) | (1 << 3)
    decoded = decode_status_flags(flags, 0)
    assert decoded["docked"] is True
    assert decoded["shields_up"] is True
    assert decoded["supercruise"] is False
    assert decoded["on_foot"] is False

    s1 = normalize_status(
        {"Flags": flags, "Pips": [4, 4, 4], "Balance": 1000, "LegalState": "Clean"}
    )
    s2 = normalize_status(
        {"Flags": flags, "Pips": [2, 6, 4], "Balance": 1000, "LegalState": "Clean"}
    )
    s3 = normalize_status(
        {"Flags": (1 << 4), "Pips": [2, 6, 4], "Balance": 1000, "LegalState": "Clean"}
    )
    assert s1["pips"] == {"sys": 2.0, "eng": 2.0, "wep": 2.0}
    # Pip-only change keeps identical significant signature
    assert status_signature(s1) == status_signature(s2)
    # Switching docked -> supercruise changes signature
    assert status_signature(s1) != status_signature(s3)


def test_rich_session_state_tracker() -> None:
    tracker = SessionStateTracker()
    tracker.update_from_journal(
        "j1",
        {"event": "LoadGame", "Commander": "Alice", "FID": "F1", "Ship": "Type9", "Credits": 100},
    )
    tracker.update_from_journal(
        "j1", {"event": "Loadout", "ShipName": "Hauler", "CargoCapacity": 720, "MaxJumpRange": 38.5}
    )
    tracker.update_from_journal(
        "j1", {"event": "MissionAccepted", "MissionID": 10, "Name": "Deliver", "Reward": 500}
    )
    tracker.update_from_journal("j1", {"event": "MissionCompleted", "MissionID": 10, "Reward": 500})
    tracker.update_from_journal(
        "j1", {"event": "CarrierStats", "Callsign": "X1Y-2Z3", "Name": "FC One", "FuelLevel": 800}
    )
    tracker.update_from_companion(
        "j1",
        "Cargo",
        {"Inventory": [{"Name": "$steel_name;", "Name_Localised": "Steel", "Count": 400}]},
    )
    tracker.update_from_companion(
        "j1",
        "NavRoute",
        {
            "Route": [
                {"StarSystem": "Sol"},
                {"StarSystem": "Barnard's Star"},
                {"StarSystem": "Sirius"},
            ]
        },
    )
    snap = tracker.get("j1").snapshot()
    assert snap["Credits"] == 600
    assert snap["CargoCapacity"] == 720
    assert snap["CargoCount"] == 400
    assert snap["Cargo"][0]["name"] == "steel"
    assert snap["NavDestination"] == "Sirius"
    assert snap["NavJumpsRemaining"] == 2
    assert snap["Carrier"]["callsign"] == "X1Y-2Z3"
    assert "Missions" not in snap  # completed mission removed


async def test_journal_watcher_companions_poller_enricher_and_replay(tmp_path: Path) -> None:
    jfile = tmp_path / "Journal.2026-12-17T200000.01.log"
    jfile.write_text(
        "\n".join(
            [
                json.dumps({"event": "LoadGame", "Commander": "Alice", "Ship": "Krait_MkII"}),
                json.dumps({"event": "FSDJump", "StarSystem": "Sol", "JumpDist": 12.4}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    status_file = tmp_path / "Status.json"
    status_file.write_text(
        json.dumps({"Flags": 1 << 0, "Pips": [4, 4, 4], "LegalState": "Clean"}),
        encoding="utf-8",
    )
    cargo_file = tmp_path / "Cargo.json"
    cargo_file.write_text(
        json.dumps({"Vessel": "Ship", "Inventory": [{"Name": "gold", "Count": 12}]}),
        encoding="utf-8",
    )

    state = StateStore(":memory:")
    await state.initialize()
    bus = EventBus()
    await bus.start()
    seen: list[InternalEvent] = []

    async def _cap(ev: InternalEvent) -> None:
        seen.append(ev)

    bus.subscribe("*", _cap, owner_id="test")
    timers = TimerService()
    guard = PermissionGuard(
        "elite_dangerous",
        [Permission.EVENT_PUBLISH, Permission.STATE_READ, Permission.STATE_WRITE],
    )
    ctx = PluginContext(
        plugin_id="elite_dangerous",
        settings={},
        guard=guard,
        state=ScopedState(guard, state),
        bus=ScopedEventBus(guard, bus),
        timers=ScopedTimers(guard, timers),
        logger=logging.getLogger("test"),
        targets=TargetRegistry(),
    )
    sessions = SessionStateTracker()
    watcher = JournalWatcher(ctx, sessions)
    target = Target(
        target_id="my_j",
        plugin="elite_dangerous.journal",
        settings={"path": str(tmp_path), "start_at_end": True, "watch_companions": True},
    )

    # First poll seeds state without emitting historical lines
    assert await watcher.poll_target(target) == 0
    assert sessions.get("my_j").Commander == "Alice"
    assert sessions.get("my_j").CargoCount == 12

    # Pip-only Status.json change -> suppressed (bump mtime to guarantee stat change)
    status_file.write_text(
        json.dumps({"Flags": 1 << 0, "Pips": [8, 2, 2], "LegalState": "Clean"}),
        encoding="utf-8",
    )
    st = status_file.stat()
    os.utime(status_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert await watcher.poll_target(target) == 0

    # Significant Status.json change (docked -> supercruise) + new journal line
    status_file.write_text(
        json.dumps({"Flags": 1 << 4, "Pips": [8, 2, 2], "LegalState": "Clean"}),
        encoding="utf-8",
    )
    st2 = status_file.stat()
    os.utime(status_file, ns=(st2.st_atime_ns, st2.st_mtime_ns + 2_000_000))
    with jfile.open("a", encoding="utf-8") as fh:
        dock_ev = {"event": "Docked", "StationName": "Galileo", "StarSystem": "Sol"}
        fh.write(json.dumps(dock_ev) + "\n")

    assert await watcher.poll_target(target) == 2

    # Poller returns full session snapshot
    poller = JournalPoller(watcher, sessions)
    snaps = await poller.poll(target, force=True)
    assert len(snaps) == 1
    assert snaps[0].event_type == "ed.session.snapshot"
    assert snaps[0].data["StationName"] == "Galileo"

    # Enricher attaches context.ed_session to an external event
    ext_ev = InternalEvent(event_type="ravencolonial.project.updated", source_id="rc")
    enriched = await EdSessionEnricher(sessions).enrich(ext_ev)
    assert enriched.context["ed_session"]["Commander"] == "Alice"
    assert enriched.context["ed_session"]["CargoCount"] == 12

    # Replay recent returns events without publishing
    replayed = await watcher.replay_recent(tmp_path, limit=2)
    assert len(replayed) == 2
    assert replayed[-1].event_type == "ed.journal.Docked"

    await bus.stop()
    await state.close()
