"""Async HTTP client for the Raven Colonial REST API."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

import aiohttp

from .models import (
    Chain,
    CmdrSettings,
    FindMarketsOptions,
    FleetCarrierView,
    FoundMarkets,
    ProjectRef,
    ProjectView,
    SupplyStatsSummary,
    encode_cmdr,
    normalize_commodity,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://ravencolonial100-awcbdvabgze4c5cq.canadacentral-01.azurewebsites.net"


class RavenColonialClient:
    """Thin async wrapper around the Raven Colonial v1 OpenAPI surface."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        api_key_header: str = "rcc-key",
        max_retries: int = 2,
    ) -> None:
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_key_header = api_key_header
        self.max_retries = max_retries

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers[self.api_key_header] = self.api_key
        return headers

    async def _request(self, method: str, path: str, *, json_body: Any = None) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        for attempt in range(self.max_retries + 1):
            try:
                async with self._session.request(
                    method, url, json=json_body, headers=self._headers()
                ) as resp:
                    text = await resp.text()
                    data: Any = None
                    if text:
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            data = text
                    if resp.status >= 500 and attempt < self.max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    return resp.status, data
            except aiohttp.ClientError as exc:
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                logger.warning("Raven Colonial request failed: %s %s (%s)", method, path, exc)
                return 0, None
        return 0, None

    async def poll_projects(self, build_ids: list[str]) -> dict[str, str]:
        if not build_ids:
            return {}
        status, data = await self._request("POST", "/api/project/poll", json_body=build_ids)
        if status == 200 and isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
        return {}

    async def get_project(self, build_id: str) -> ProjectView | None:
        status, data = await self._request("GET", f"/api/project/{quote(build_id, safe='')}")
        if status == 200 and isinstance(data, dict):
            return ProjectView.model_validate(data)
        return None

    async def get_project_stats(self, build_id: str) -> SupplyStatsSummary | None:
        status, data = await self._request("GET", f"/api/project/{quote(build_id, safe='')}/stats")
        if status == 200 and isinstance(data, dict):
            return SupplyStatsSummary.model_validate(data)
        return None

    async def get_project_by_market(
        self, system_address: int, market_id: int
    ) -> ProjectView | None:
        status, data = await self._request("GET", f"/api/System/{system_address}/{market_id}")
        if status == 200 and isinstance(data, dict):
            return ProjectView.model_validate(data)
        return None

    async def get_system_projects(self, id64_or_name: str | int) -> list[ProjectRef]:
        seg = quote(str(id64_or_name), safe="")
        status, data = await self._request("GET", f"/api/System/{seg}")
        if status == 200 and isinstance(data, list):
            return [ProjectRef.model_validate(item) for item in data]
        return []

    async def get_cmdr_active(self, cmdr: str) -> list[ProjectView]:
        status, data = await self._request("GET", f"/api/Cmdr/{encode_cmdr(cmdr)}/active")
        if status == 200 and isinstance(data, list):
            return [ProjectView.model_validate(item) for item in data]
        return []

    async def get_cmdr_refs(self, cmdr: str) -> list[ProjectRef]:
        status, data = await self._request("GET", f"/api/Cmdr/{encode_cmdr(cmdr)}/refs")
        if status == 200 and isinstance(data, list):
            return [ProjectRef.model_validate(item) for item in data]
        return []

    async def get_cmdr_settings(self) -> CmdrSettings | None:
        status, data = await self._request("GET", "/api/Cmdr/_")
        if status == 200 and isinstance(data, dict):
            return CmdrSettings.model_validate(data)
        return None

    async def get_chain(self, chain_id: str) -> Chain | None:
        status, data = await self._request("GET", f"/api/Chain/{quote(chain_id, safe='')}")
        if status == 200 and isinstance(data, dict):
            return Chain.model_validate(data)
        return None

    async def get_fleet_carrier(self, market_id: int) -> FleetCarrierView | None:
        status, data = await self._request("GET", f"/api/FC/{market_id}")
        if status == 200 and isinstance(data, dict):
            return FleetCarrierView.model_validate(data)
        return None

    async def get_project_fc_cargo(self, build_id: str) -> dict[str, dict[str, int]]:
        status, data = await self._request("GET", f"/api/project/{quote(build_id, safe='')}/fc")
        if status == 200 and isinstance(data, dict):
            out: dict[str, dict[str, int]] = {}
            for fc_key, cargo in data.items():
                if isinstance(cargo, dict):
                    out[str(fc_key)] = {str(k): int(v) for k, v in cargo.items()}
            return out
        return {}

    async def find_project_markets(
        self, build_id: str, options: FindMarketsOptions | None = None
    ) -> FoundMarkets | None:
        opts = options or FindMarketsOptions()
        body = opts.model_dump(exclude_none=True)
        status, data = await self._request(
            "POST", f"/api/project/{quote(build_id, safe='')}/markets", json_body=body
        )
        if status == 200 and isinstance(data, dict):
            return FoundMarkets.model_validate(data)
        return None

    async def find_markets(self, options: FindMarketsOptions) -> FoundMarkets | None:
        body = options.model_dump(exclude_none=True)
        status, data = await self._request("POST", "/api/project/markets", json_body=body)
        if status == 200 and isinstance(data, dict):
            return FoundMarkets.model_validate(data)
        return None

    # --- Opt-in write-back endpoints (used only by RavenColonialRecorderSink) ---

    async def contribute_by_market(
        self, system_address: int, market_id: int, cmdr: str, cargo: dict[str, int]
    ) -> bool:
        normalized = {normalize_commodity(k): int(v) for k, v in cargo.items() if int(v) > 0}
        if not normalized:
            return True
        status, _ = await self._request(
            "POST",
            f"/api/system/{system_address}/{market_id}/contribute/{encode_cmdr(cmdr)}",
            json_body=normalized,
        )
        return 200 <= status < 300

    async def patch_project(self, build_id: str, patch: dict[str, Any]) -> bool:
        status, _ = await self._request(
            "PATCH", f"/api/project/{quote(build_id, safe='')}", json_body=patch
        )
        return 200 <= status < 300

    async def complete_project(self, build_id: str) -> bool:
        status, _ = await self._request("POST", f"/api/project/{quote(build_id, safe='')}/complete")
        return 200 <= status < 300
