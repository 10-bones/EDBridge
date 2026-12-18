"""Async HTTP client for the EDSM (Elite Dangerous Star Map) API v1."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://www.edsm.net"


class EdsmClient:
    """Thin, cached async wrapper around EDSM's system and commander v1 APIs."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        commander_name: str = "",
        cache_ttl_seconds: float = 300.0,
    ) -> None:
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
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

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}{path}"
        async with self._session.get(url, params=params) as resp:
            if resp.status >= 400:
                text = await resp.text()
                raise RuntimeError(f"EDSM HTTP {resp.status} for {path}: {text[:200]}")
            return await resp.json(content_type=None)

    async def get_server_status(self) -> dict[str, Any] | None:
        data = await self._get_json("/api-status-v1/elite-server")
        return data if isinstance(data, dict) else None

    async def get_system(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json(
            "/api-v1/system",
            params={
                "systemName": system_name,
                "showId": 1,
                "showCoordinates": 1,
                "showPermit": 1,
                "showInformation": 1,
                "showPrimaryStar": 1,
            },
        )
        # EDSM returns [] when a system is unknown
        return data if isinstance(data, dict) and data.get("name") else None

    async def get_factions(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json("/api-system-v1/factions", params={"systemName": system_name})
        return data if isinstance(data, dict) else None

    async def get_stations(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json("/api-system-v1/stations", params={"systemName": system_name})
        return data if isinstance(data, dict) else None

    async def get_bodies(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json("/api-system-v1/bodies", params={"systemName": system_name})
        return data if isinstance(data, dict) else None

    async def get_traffic(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json("/api-system-v1/traffic", params={"systemName": system_name})
        return data if isinstance(data, dict) else None

    async def get_deaths(self, system_name: str) -> dict[str, Any] | None:
        data = await self._get_json("/api-system-v1/deaths", params={"systemName": system_name})
        return data if isinstance(data, dict) else None

    async def get_system_bundle(
        self,
        system_name: str,
        *,
        include_factions: bool = True,
        include_stations: bool = True,
        include_bodies: bool = False,
        include_traffic: bool = True,
        force: bool = False,
    ) -> dict[str, Any] | None:
        name = system_name.strip()
        if not name:
            return None
        cache_key = (
            f"sys:{name.lower()}:{int(include_factions)}:{int(include_stations)}"
            f":{int(include_bodies)}:{int(include_traffic)}"
        )
        if not force:
            ok, cached = self._get_cached(cache_key)
            if ok:
                return cached

        base = await self.get_system(name)
        if base is None:
            return None

        tasks: dict[str, Any] = {}
        if include_factions:
            tasks["factions"] = self.get_factions(name)
        if include_stations:
            tasks["stations"] = self.get_stations(name)
        if include_bodies:
            tasks["bodies"] = self.get_bodies(name)
        if include_traffic:
            tasks["traffic"] = self.get_traffic(name)
            tasks["deaths"] = self.get_deaths(name)

        extras: dict[str, Any] = {}
        if tasks:
            keys = list(tasks.keys())
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            for k, res in zip(keys, results, strict=True):
                if isinstance(res, Exception):
                    logger.debug("EDSM %s lookup failed for %s: %s", k, name, res)
                    extras[k] = None
                else:
                    extras[k] = res

        sys_id = base.get("id")
        edsm_url = (
            f"{self.base_url}/en/system/id/{sys_id}/name/{quote(str(base['name']))}"
            if sys_id
            else ""
        )
        bundle: dict[str, Any] = {
            "id": sys_id,
            "id64": base.get("id64"),
            "name": base.get("name"),
            "coords": base.get("coords"),
            "coordsLocked": base.get("coordsLocked"),
            "requirePermit": bool(base.get("requirePermit", False)),
            "permitName": base.get("permitName") or "",
            "information": base.get("information") or {},
            "primaryStar": base.get("primaryStar") or {},
            "url": edsm_url,
        }

        if include_factions and isinstance(extras.get("factions"), dict):
            f_data = extras["factions"]
            f_list = f_data.get("factions") or []
            bundle["controllingFaction"] = f_data.get("controllingFaction")
            bundle["factionCount"] = len(f_list)
            bundle["factions"] = f_list

        if include_stations and isinstance(extras.get("stations"), dict):
            s_list = extras["stations"].get("stations") or []
            bundle["stationCount"] = len(s_list)
            bundle["stations"] = [
                {
                    "id": s.get("id"),
                    "marketId": s.get("marketId"),
                    "name": s.get("name"),
                    "type": s.get("type"),
                    "distanceToArrival": s.get("distanceToArrival"),
                    "allegiance": s.get("allegiance"),
                    "government": s.get("government"),
                    "economy": s.get("economy"),
                    "secondEconomy": s.get("secondEconomy"),
                    "haveMarket": s.get("haveMarket"),
                    "haveShipyard": s.get("haveShipyard"),
                    "haveOutfitting": s.get("haveOutfitting"),
                }
                for s in s_list
                if isinstance(s, dict)
            ]

        if include_bodies and isinstance(extras.get("bodies"), dict):
            b_list = extras["bodies"].get("bodies") or []
            bundle["bodyCount"] = len(b_list)
            bundle["bodies"] = b_list

        if include_traffic:
            if isinstance(extras.get("traffic"), dict):
                bundle["traffic"] = extras["traffic"].get("traffic") or {}
            if isinstance(extras.get("deaths"), dict):
                bundle["deaths"] = extras["deaths"].get("deaths") or {}

        self._set_cached(cache_key, bundle)
        return bundle

    async def get_commander_position(self, commander_name: str = "") -> dict[str, Any] | None:
        cmdr = (commander_name or self.commander_name).strip()
        if not cmdr:
            return None
        params: dict[str, Any] = {
            "commanderName": cmdr,
            "showId": 1,
            "showCoordinates": 1,
        }
        if self.api_key:
            params["apiKey"] = self.api_key
        data = await self._get_json("/api-commander-v1/get-position", params=params)
        return data if isinstance(data, dict) and data.get("msgnum") == 100 else None

    async def get_commander_ranks(self, commander_name: str = "") -> dict[str, Any] | None:
        cmdr = (commander_name or self.commander_name).strip()
        if not cmdr:
            return None
        params: dict[str, Any] = {"commanderName": cmdr}
        if self.api_key:
            params["apiKey"] = self.api_key
        data = await self._get_json("/api-commander-v1/get-ranks", params=params)
        return data if isinstance(data, dict) and data.get("msgnum") == 100 else None

    async def get_commander_credits(self, commander_name: str = "") -> dict[str, Any] | None:
        cmdr = (commander_name or self.commander_name).strip()
        if not cmdr or not self.api_key:
            return None
        data = await self._get_json(
            "/api-commander-v1/get-credits",
            params={"commanderName": cmdr, "apiKey": self.api_key},
        )
        return data if isinstance(data, dict) and data.get("msgnum") == 100 else None

    async def get_commander_bundle(
        self, commander_name: str = "", *, force: bool = False
    ) -> dict[str, Any] | None:
        cmdr = (commander_name or self.commander_name).strip()
        if not cmdr:
            return None
        cache_key = f"cmdr:{cmdr.lower()}"
        if not force:
            ok, cached = self._get_cached(cache_key)
            if ok:
                return cached

        pos, ranks, credits = await asyncio.gather(
            self.get_commander_position(cmdr),
            self.get_commander_ranks(cmdr),
            self.get_commander_credits(cmdr),
            return_exceptions=True,
        )
        bundle: dict[str, Any] = {"commanderName": cmdr}
        if isinstance(pos, dict):
            bundle["position"] = {
                "system": pos.get("system"),
                "systemId": pos.get("systemId"),
                "systemId64": pos.get("systemId64"),
                "coordinates": pos.get("coordinates"),
                "date": pos.get("date"),
                "station": pos.get("station"),
                "isDocked": pos.get("isDocked"),
                "shipType": pos.get("shipType"),
                "shipFuel": pos.get("shipFuel"),
            }
        if isinstance(ranks, dict):
            bundle["ranks"] = ranks.get("ranks") or {}
            bundle["ranksVerbose"] = ranks.get("ranksVerbose") or {}
            bundle["progress"] = ranks.get("progress") or {}
        if isinstance(credits, dict):
            cred_list = credits.get("credits") or []
            latest = cred_list[0] if cred_list and isinstance(cred_list[0], dict) else {}
            bundle["balance"] = latest.get("balance")
            bundle["loan"] = latest.get("loan")
            bundle["creditsDate"] = latest.get("date")

        if len(bundle) == 1:
            return None
        self._set_cached(cache_key, bundle)
        return bundle
