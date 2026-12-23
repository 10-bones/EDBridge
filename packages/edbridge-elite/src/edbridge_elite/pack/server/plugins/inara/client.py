"""Async HTTP client for the Inara API v1 (https://inara.cz/inapi/v1/)."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://inara.cz/inapi/v1/"

# Standard Elite Dangerous rank titles (including Odyssey Elite I–V)
_ELITE_SUFFIX = ["", " I", " II", " III", " IV", " V"]

COMBAT_RANKS = [
    "Harmless",
    "Mostly Harmless",
    "Novice",
    "Competent",
    "Expert",
    "Master",
    "Dangerous",
    "Deadly",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]
TRADE_RANKS = [
    "Penniless",
    "Mostly Penniless",
    "Peddler",
    "Dealer",
    "Merchant",
    "Broker",
    "Entrepreneur",
    "Tycoon",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]
EXPLORE_RANKS = [
    "Aimless",
    "Mostly Aimless",
    "Scout",
    "Surveyor",
    "Trailblazer",
    "Pathfinder",
    "Ranger",
    "Pioneer",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]
CQC_RANKS = [
    "Helpless",
    "Mostly Helpless",
    "Amateur",
    "Semi Professional",
    "Professional",
    "Champion",
    "Hero",
    "Gladiator",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]
EMPIRE_RANKS = [
    "None",
    "Outsider",
    "Serf",
    "Master",
    "Squire",
    "Knight",
    "Lord",
    "Baron",
    "Viscount",
    "Count",
    "Earl",
    "Marquis",
    "Duke",
    "Prince",
    "King",
]
FEDERATION_RANKS = [
    "None",
    "Recruit",
    "Cadet",
    "Midshipman",
    "Petty Officer",
    "Chief Petty Officer",
    "Warrant Officer",
    "Ensign",
    "Lieutenant",
    "Lt. Commander",
    "Post Commander",
    "Post Captain",
    "Rear Admiral",
    "Vice Admiral",
    "Admiral",
]
MERCENARY_RANKS = [
    "Defenceless",
    "Mostly Defenceless",
    "Rookie",
    "Soldier",
    "Gunslinger",
    "Warrior",
    "Gladiator",
    "Deadeye",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]
EXOBIO_RANKS = [
    "Directionless",
    "Mostly Directionless",
    "Compiler",
    "Collector",
    "Cataloguer",
    "Taxonomist",
    "Ecologist",
    "Geneticist",
    *[f"Elite{s}" for s in _ELITE_SUFFIX],
]

RANK_TABLES: dict[str, list[str]] = {
    "combat": COMBAT_RANKS,
    "trade": TRADE_RANKS,
    "exploration": EXPLORE_RANKS,
    "explore": EXPLORE_RANKS,
    "cqc": CQC_RANKS,
    "empire": EMPIRE_RANKS,
    "federation": FEDERATION_RANKS,
    "soldier": MERCENARY_RANKS,
    "mercenary": MERCENARY_RANKS,
    "exobiologist": EXOBIO_RANKS,
}


def rank_title(rank_name: str, rank_value: int) -> str:
    table = RANK_TABLES.get(rank_name.lower())
    if not table or rank_value < 0:
        return str(rank_value)
    if rank_value >= len(table):
        return table[-1]
    return table[rank_value]


def normalize_commander_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Build a template-friendly normalized commander summary alongside raw data."""
    ranks: dict[str, dict[str, Any]] = {}
    for entry in raw.get("commanderRanksPilot") or []:
        if not isinstance(entry, dict):
            continue
        rname = str(entry.get("rankName", "")).lower()
        if not rname:
            continue
        rval = int(entry.get("rankValue", 0) or 0)
        prog = float(entry.get("rankProgress", 0.0) or 0.0)
        if prog <= 1.0:
            prog = round(prog * 100.0, 1)
        ranks[rname] = {
            "value": rval,
            "title": rank_title(rname, rval),
            "progress": prog,
        }
    return {
        "userID": raw.get("userID"),
        "userName": raw.get("userName"),
        "commanderName": raw.get("commanderName") or raw.get("userName") or "",
        "ranks": ranks,
        "squadron": raw.get("commanderSquadron"),
        "mainShip": raw.get("commanderMainShip"),
        "preferredPowerName": raw.get("preferredPowerName") or "",
        "preferredAllegianceName": raw.get("preferredAllegianceName") or "",
        "preferredGameRole": raw.get("preferredGameRole") or "",
        "avatarImageURL": raw.get("avatarImageURL") or "",
        "inaraURL": raw.get("inaraURL") or "",
        "profile": raw,
    }


class InaraClient:
    """Thin, rate-limit-friendly async wrapper around the Inara API v1."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        app_name: str = "EDBridge",
        app_version: str = "0.1.0",
        commander_name: str = "",
        cache_ttl_seconds: float = 300.0,
    ) -> None:
        self._session = session
        self.base_url = base_url
        self.api_key = api_key.strip()
        self.app_name = app_name
        self.app_version = app_version
        self.commander_name = commander_name.strip()
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._cache: dict[str, tuple[float, Any]] = {}

    def _get_cached(self, key: str) -> tuple[bool, Any]:
        if self.cache_ttl_seconds <= 0:
            return False, None
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return True, hit[1]
        return False, None

    def _set_cached(self, key: str, value: Any) -> None:
        if self.cache_ttl_seconds > 0:
            self._cache[key] = (time.monotonic() + self.cache_ttl_seconds, value)

    async def call_events(
        self,
        events: list[dict[str, Any]],
        *,
        commander_name: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self.api_key:
            raise ValueError("Inara API key is not configured")
        header: dict[str, Any] = {
            "appName": self.app_name,
            "appVersion": self.app_version,
            "isBeingDeveloped": False,
            "APIkey": self.api_key,
        }
        cmdr = (commander_name if commander_name is not None else self.commander_name).strip()
        if cmdr:
            header["commanderName"] = cmdr
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload_events = [
            {
                "eventName": ev["eventName"],
                "eventTimestamp": ev.get("eventTimestamp", now_iso),
                "eventData": ev.get("eventData", {}),
            }
            for ev in events
        ]
        async with self._session.post(
            self.base_url,
            json={"header": header, "events": payload_events},
        ) as resp:
            if resp.status >= 400:
                text = await resp.text()
                raise RuntimeError(f"Inara HTTP {resp.status}: {text[:200]}")
            body = await resp.json(content_type=None)

        hdr = body.get("header") or {}
        hdr_status = int(hdr.get("eventStatus", 200))
        if hdr_status >= 400:
            msg = hdr.get("eventStatusText") or f"Inara header error {hdr_status}"
            raise RuntimeError(str(msg))
        return list(body.get("events") or [])

    async def get_commander_profile(
        self,
        search_name: str = "",
        *,
        force: bool = False,
    ) -> dict[str, Any] | None:
        target = search_name.strip() or self.commander_name
        cache_key = f"cmdr:{target.lower()}"
        if not force:
            ok, cached = self._get_cached(cache_key)
            if ok:
                return cached

        event_data: dict[str, Any] = {}
        if target:
            event_data["searchName"] = target
        results = await self.call_events(
            [{"eventName": "getCommanderProfile", "eventData": event_data}]
        )
        if not results:
            return None
        first = results[0]
        status = int(first.get("eventStatus", 200))
        if status == 204 or status >= 400:
            logger.debug(
                "Inara getCommanderProfile(%s) status=%s text=%s",
                target,
                status,
                first.get("eventStatusText"),
            )
            return None
        raw = first.get("eventData")
        if not isinstance(raw, dict):
            return None
        normalized = normalize_commander_profile(raw)
        self._set_cached(cache_key, normalized)
        return normalized

    async def get_community_goals(self, *, force: bool = False) -> list[dict[str, Any]]:
        cache_key = "cg:recent"
        if not force:
            ok, cached = self._get_cached(cache_key)
            if ok:
                return cached

        results = await self.call_events(
            [{"eventName": "getCommunityGoalsRecent", "eventData": []}]
        )
        if not results:
            return []
        first = results[0]
        data = first.get("eventData")
        goals = data if isinstance(data, list) else []
        self._set_cached(cache_key, goals)
        return goals
