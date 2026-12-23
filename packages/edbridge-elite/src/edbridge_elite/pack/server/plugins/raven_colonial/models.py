"""Typed Pydantic models and helpers for the Raven Colonial API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field


def normalize_commodity(name: str) -> str:
    """Normalize an ED commodity identifier to lowercase, language-agnostic form.

    Example: ``"$liquidoxygen_name;"`` -> ``"liquidoxygen"``.
    """
    cleaned = name.strip().lower()
    if cleaned.startswith("$"):
        cleaned = cleaned[1:]
    if cleaned.endswith("_name;"):
        cleaned = cleaned[:-6]
    elif cleaned.endswith(";"):
        cleaned = cleaned[:-1]
    return cleaned.replace(" ", "").replace("_", "")


def encode_cmdr(name: str) -> str:
    """Lowercase and URL-encode a Commander name per Raven Colonial API rules."""
    return quote(name.strip().lower(), safe="")


def progress_bar(pct: float, width: int = 12) -> str:
    """Render a compact Unicode progress bar."""
    clamped = max(0.0, min(100.0, pct))
    filled = round((clamped / 100.0) * width)
    return "█" * filled + "░" * (width - filled)


class ProjectRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    buildId: str
    buildType: str = ""
    buildName: str = ""
    marketId: int | None = None
    systemAddress: int | None = None
    systemName: str = ""
    maxNeed: int = 0
    complete: bool = False
    timestamp: str | None = None


class ProjectFC(BaseModel):
    model_config = ConfigDict(extra="ignore")

    marketId: int | None = None
    name: str = ""
    displayName: str = ""
    systemName: str | None = None
    assign: list[str] = Field(default_factory=list)


class ProjectView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    buildId: str
    buildType: str = ""
    buildName: str = ""
    systemName: str = ""
    systemAddress: int | None = None
    marketId: int | None = None
    sumNeed: int = 0
    maxNeed: int = 0
    complete: bool = False
    commodities: dict[str, int] = Field(default_factory=dict)
    ready: list[str] = Field(default_factory=list)
    linkedFC: list[ProjectFC] = Field(default_factory=list)
    commanders: dict[str, list[str]] | None = None
    notes: str | None = None
    architectName: str | None = None
    timeDue: str | None = None
    timeCompleted: str | None = None
    timestamp: str | None = None

    @property
    def delivered(self) -> int:
        return max(0, self.maxNeed - self.sumNeed)

    @property
    def percent_complete(self) -> float:
        if self.complete:
            return 100.0
        if self.maxNeed <= 0:
            return 0.0
        return round((self.delivered / self.maxNeed) * 100.0, 2)


class SupplyStats(BaseModel):
    model_config = ConfigDict(extra="ignore")

    time: str | None = None
    countCargo: int = 0
    countDeliveries: int = 0
    cmdrs: dict[str, int] = Field(default_factory=dict)


class SupplyStatsSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    buildId: str
    totalCargo: int = 0
    totalDeliveries: int = 0
    start: str | None = None
    end: str | None = None
    cmdrs: dict[str, int] = Field(default_factory=dict)
    stats: list[SupplyStats] = Field(default_factory=list)


class FleetCarrierView(BaseModel):
    model_config = ConfigDict(extra="ignore")

    marketId: int | None = None
    name: str = ""
    displayName: str = ""
    owner: str | None = None
    systemName: str | None = None
    cargo: dict[str, int] = Field(default_factory=dict)
    lastRefresh: str | None = None


class Chain(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str = ""
    owner: str = ""
    systems: list[dict[str, Any]] = Field(default_factory=list)
    notes: str | None = None


class CmdrSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fid: str = ""
    cmdr: str = ""
    lastLogin: str = ""
    primaryBuildId: str | None = None


class FindMarketsOptions(BaseModel):
    """Request body for POST /api/project/{buildId}/markets."""

    shipSize: str = "large"
    refSystem: str | None = None
    maxDistance: int = 50
    maxArrival: int | None = None
    noSurface: bool = False
    noFC: bool = True
    requireNeed: bool = False
    hasShipyard: bool = False
    commodities: dict[str, int] | None = None
    buildIds: list[str] | None = None


class MarketSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    marketId: int
    stationName: str = ""
    type: str | None = None
    economy: str | None = None
    updatedAt: str = ""
    supplies: dict[str, int] = Field(default_factory=dict)
    surface: bool = False
    padSize: str = ""
    bodyName: str | None = None
    systemName: str = ""
    distance: float = 0.0
    distanceToArrival: float = 0.0


class FoundMarkets(BaseModel):
    model_config = ConfigDict(extra="ignore")

    preparedAt: str = ""
    buildId: str | None = None
    systemName: str = ""
    commodities: dict[str, int] | None = None
    markets: list[MarketSummary] = Field(default_factory=list)
