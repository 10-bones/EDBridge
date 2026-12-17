"""Local Elite Dangerous Journal.*.log watcher with rollover and SQLite checkpoints."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.permissions import PluginContext
from edbridge.core.targets import Target
from edbridge.plugins.elite_dangerous.session import SessionStateTracker, entry_to_traits

logger = logging.getLogger(__name__)

_DEFAULT_EVENTS = {
    "ColonisationContribution",
    "ColonisationConstructionDepot",
    "Docked",
    "FSDJump",
}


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
    # Only consume complete newline-terminated lines so partial writes aren't dropped
    last_nl = text.rfind("\n")
    if last_nl == -1:
        return [], offset
    complete = text[: last_nl + 1]
    consumed_bytes = len(complete.encode("utf-8"))
    return complete.splitlines(), offset + consumed_bytes


class JournalWatcher:
    """Polls a local ED journal folder via a Core-spawned interval timer."""

    def __init__(self, ctx: PluginContext, sessions: SessionStateTracker) -> None:
        self._ctx = ctx
        self._sessions = sessions

    async def poll_target(self, target: Target) -> int:
        raw_path = str(target.settings.get("path", "")).strip()
        if not raw_path:
            return 0
        directory = Path(raw_path)
        latest = await asyncio.to_thread(_find_latest_journal, directory)
        if latest is None:
            return 0

        cp_key = f"journal_cp:{target.target_id}"
        cp: dict[str, Any] | None = await self._ctx.state.get(cp_key)
        start_at_end = bool(target.settings.get("start_at_end", True))

        if cp is None:
            if start_at_end:
                # Seed session state from existing lines without emitting historical events
                lines, end_offset = await asyncio.to_thread(_read_lines_from, latest, 0)
                for line in lines:
                    self._seed_line(target.target_id, line)
                await self._ctx.state.set(cp_key, {"file": latest.name, "offset": end_offset})
                return 0
            offset = 0
        elif cp.get("file") != latest.name:
            # Rolled over to a new Journal file: drain remainder of previous file first
            prev = directory / str(cp["file"])
            if prev.is_file():
                prev_lines, _ = await asyncio.to_thread(
                    _read_lines_from, prev, int(cp.get("offset", 0))
                )
                await self._process_lines(target, prev_lines)
            offset = 0
        else:
            offset = int(cp.get("offset", 0))

        lines, new_offset = await asyncio.to_thread(_read_lines_from, latest, offset)
        emitted = await self._process_lines(target, lines)
        if cp is None or cp.get("file") != latest.name or new_offset != offset:
            await self._ctx.state.set(cp_key, {"file": latest.name, "offset": new_offset})
        return emitted

    def _seed_line(self, target_id: str, line: str) -> None:
        try:
            entry = json.loads(line)
            if isinstance(entry, dict):
                self._sessions.update_from_journal(target_id, entry)
        except json.JSONDecodeError:
            pass

    async def _process_lines(self, target: Target, lines: list[str]) -> int:
        allowlist = set(target.settings.get("events", _DEFAULT_EVENTS))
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
            if allowlist and ev_name not in allowlist:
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
