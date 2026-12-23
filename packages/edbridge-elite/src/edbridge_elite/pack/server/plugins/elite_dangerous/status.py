"""Elite Dangerous Status.json bitmask decoder and Saved Games path auto-detection."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

# Official ED Player Journal Status.json Flags (bits 0..31)
FLAGS_BITS: dict[int, str] = {
    0: "docked",
    1: "landed",
    2: "landing_gear",
    3: "shields_up",
    4: "supercruise",
    5: "flight_assist_off",
    6: "hardpoints",
    7: "in_wing",
    8: "lights_on",
    9: "cargo_scoop",
    10: "silent_running",
    11: "scooping_fuel",
    12: "srv_handbrake",
    13: "srv_turret",
    14: "srv_under_ship",
    15: "srv_drive_assist",
    16: "fsd_mass_locked",
    17: "fsd_charging",
    18: "fsd_cooldown",
    19: "low_fuel",
    20: "overheating",
    21: "has_lat_long",
    22: "is_in_danger",
    23: "being_interdicted",
    24: "in_main_ship",
    25: "in_fighter",
    26: "in_srv",
    27: "hud_analysis_mode",
    28: "night_vision",
    29: "altitude_from_average_radius",
    30: "fsd_jump",
    31: "srv_high_beam",
}

# Odyssey Flags2 (bits 0..19)
FLAGS2_BITS: dict[int, str] = {
    0: "on_foot",
    1: "in_taxi",
    2: "in_multicrew",
    3: "on_foot_in_station",
    4: "on_foot_on_planet",
    5: "aim_down_sight",
    6: "low_oxygen",
    7: "low_health",
    8: "cold",
    9: "hot",
    10: "very_cold",
    11: "very_hot",
    12: "glide_mode",
    13: "on_foot_in_hangar",
    14: "on_foot_social_space",
    15: "on_foot_exterior",
    16: "breathable_atmosphere",
    17: "telepresence_multicrew",
    18: "physical_multicrew",
    19: "fsd_hyperdrive_charging",
}

# Meaningful state transitions that emit ed.status.changed (avoids 1s pip/coord spam)
SIGNIFICANT_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "docked",
        "landed",
        "supercruise",
        "hardpoints",
        "silent_running",
        "scooping_fuel",
        "fsd_charging",
        "low_fuel",
        "overheating",
        "is_in_danger",
        "being_interdicted",
        "in_main_ship",
        "in_fighter",
        "in_srv",
        "in_wing",
        "on_foot",
        "in_taxi",
        "low_oxygen",
        "low_health",
        "glide_mode",
    }
)

GUI_FOCUS_NAMES: dict[int, str] = {
    0: "NoFocus",
    1: "InternalPanel",
    2: "ExternalPanel",
    3: "CommsPanel",
    4: "RolePanel",
    5: "StationServices",
    6: "GalaxyMap",
    7: "SystemMap",
    8: "Orrery",
    9: "FSS",
    10: "SAA",
    11: "Codex",
}


def decode_status_flags(flags: int, flags2: int = 0) -> dict[str, bool]:
    """Decode Status.json Flags and Flags2 bitmasks into named booleans."""
    out: dict[str, bool] = {}
    for bit, name in FLAGS_BITS.items():
        out[name] = bool(flags & (1 << bit))
    for bit, name in FLAGS2_BITS.items():
        out[name] = bool(flags2 & (1 << bit))
    return out


def normalize_status(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert raw Status.json dict into a clean, template-friendly telemetry dict."""
    flags_int = int(raw.get("Flags") or 0)
    flags2_int = int(raw.get("Flags2") or 0)
    decoded = decode_status_flags(flags_int, flags2_int)
    pips_raw = raw.get("Pips")
    pips = (
        {"sys": pips_raw[0] / 2.0, "eng": pips_raw[1] / 2.0, "wep": pips_raw[2] / 2.0}
        if isinstance(pips_raw, list) and len(pips_raw) == 3
        else None
    )
    gui_id = raw.get("GuiFocus")
    out: dict[str, Any] = {
        "timestamp": raw.get("timestamp"),
        "flags": decoded,
        "guiFocus": GUI_FOCUS_NAMES.get(int(gui_id), str(gui_id)) if gui_id is not None else None,
        "pips": pips,
        "fireGroup": raw.get("FireGroup"),
        "fuel": raw.get("Fuel"),
        "cargo": raw.get("Cargo"),
        "legalState": raw.get("LegalState"),
        "balance": raw.get("Balance"),
        "destination": raw.get("Destination"),
        "bodyName": raw.get("BodyName"),
        "planetRadius": raw.get("PlanetRadius"),
        "latitude": raw.get("Latitude"),
        "longitude": raw.get("Longitude"),
        "altitude": raw.get("Altitude"),
        "heading": raw.get("Heading"),
        "oxygen": raw.get("Oxygen"),
        "health": raw.get("Health"),
        "temperature": raw.get("Temperature"),
        "gravity": raw.get("Gravity"),
        "selectedWeapon": raw.get("SelectedWeapon_Localised") or raw.get("SelectedWeapon"),
    }
    return {k: v for k, v in out.items() if v is not None}


def status_signature(normalized: dict[str, Any]) -> tuple[Any, ...]:
    """Return a compact hashable signature of meaningful status fields for diffing."""
    flags = normalized.get("flags") or {}
    return (
        *(bool(flags.get(k, False)) for k in sorted(SIGNIFICANT_STATUS_KEYS)),
        normalized.get("legalState"),
        normalized.get("bodyName"),
    )


def detect_journal_dir() -> str | None:
    """Locate the local Elite Dangerous Saved Games journal folder if present."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
            guid = "{4C5C32FF-BB9D-43B0-B5B4-2D72E54EAAA4}"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                saved_games, _ = winreg.QueryValueEx(key, guid)
                if saved_games:
                    base = Path(str(saved_games))
                    candidates.append(base / "Frontier Developments" / "Elite Dangerous")
        except OSError:
            pass
    home = Path(os.path.expanduser("~"))
    candidates.append(home / "Saved Games" / "Frontier Developments" / "Elite Dangerous")
    # Common Proton / SteamDeck path (harmless no-op on Windows)
    candidates.append(
        home
        / ".local/share/Steam/steamapps/compatdata/359320/pfx/drive_c/users/steamuser"
        / "Saved Games/Frontier Developments/Elite Dangerous"
    )
    for cand in candidates:
        try:
            if cand.is_dir():
                return str(cand)
        except OSError:
            continue
    return None
