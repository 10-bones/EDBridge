"""Registered Target model and TargetRegistry."""

from __future__ import annotations

import hmac
from typing import Any

from pydantic import BaseModel, Field


class Target(BaseModel):
    """A named entity monitored, polled, or tracked by ED-Bridge."""

    target_id: str
    plugin: str
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TargetRegistry:
    """In-memory registry of all configured and dynamically registered targets."""

    def __init__(self) -> None:
        self._targets: dict[str, Target] = {}

    def register(self, target: Target) -> None:
        self._targets[target.target_id] = target

    def unregister(self, target_id: str) -> Target | None:
        return self._targets.pop(target_id, None)

    def get(self, target_id: str) -> Target | None:
        return self._targets.get(target_id)

    def list_all(self, *, enabled_only: bool = False) -> list[Target]:
        targets = list(self._targets.values())
        if enabled_only:
            return [t for t in targets if t.enabled]
        return targets

    def find_by_plugin(self, plugin: str, *, enabled_only: bool = True) -> list[Target]:
        return [
            t
            for t in self._targets.values()
            if t.plugin == plugin and (not enabled_only or t.enabled)
        ]

    def find_by_tag(self, tag: str, *, enabled_only: bool = True) -> list[Target]:
        return [
            t for t in self._targets.values() if tag in t.tags and (not enabled_only or t.enabled)
        ]

    def find_by_ingest_token(self, source_type: str | None, token: str) -> Target | None:
        """Match an enabled target using constant-time token comparison.

        When ``source_type`` is None, any target carrying a matching ingest token is accepted.
        """
        if not token:
            return None
        for target in self._targets.values():
            if not target.enabled:
                continue
            if source_type is not None and target.plugin != source_type:
                continue
            expected = str(target.settings.get("ingest_token", ""))
            if expected and hmac.compare_digest(expected, token):
                return target
        return None
