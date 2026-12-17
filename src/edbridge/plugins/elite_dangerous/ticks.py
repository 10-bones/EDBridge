"""Elite Dangerous weekly maintenance and daily BGS tick tracker."""

from __future__ import annotations

import logging

import aiohttp

from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.permissions import PluginContext
from edbridge.core.targets import Target

logger = logging.getLogger(__name__)

DEFAULT_BGS_TICK_URL = "https://elitebgs.app/api/ebgs/v5/ticks"


class TickTracker:
    """Emits ed.tick.weekly and ed.tick.bgs events driven by Core-spawned timers."""

    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    async def emit_weekly_tick(self, target: Target) -> None:
        ev = InternalEvent(
            event_type="ed.tick.weekly",
            source_id="elite_dangerous.ticks",
            target_id=target.target_id,
            trigger_mode=TriggerMode.TIMED,
            data={"kind": "weekly_maintenance"},
        )
        await self._ctx.bus.publish(ev)

    async def check_bgs_tick(self, target: Target) -> bool:
        url = str(target.settings.get("bgs_tick_url", DEFAULT_BGS_TICK_URL)).strip()
        if not url:
            return False
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    return False
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug("BGS tick check failed (non-fatal): %s", exc)
            return False

        if not isinstance(data, list) or not data:
            return False
        latest = data[0]
        tick_time = str(latest.get("time", "")).strip()
        if not tick_time:
            return False

        state_key = f"bgs_last_tick:{target.target_id}"
        prev = await self._ctx.state.get(state_key)
        if prev == tick_time:
            return False

        await self._ctx.state.set(state_key, tick_time)
        if prev is None:
            # First run: record baseline without firing a stale historical tick
            return False

        ev = InternalEvent(
            event_type="ed.tick.bgs",
            source_id="elite_dangerous.ticks",
            target_id=target.target_id,
            trigger_mode=TriggerMode.TIMED,
            data={"kind": "bgs", "time": tick_time},
        )
        await self._ctx.bus.publish(ev)
        return True
