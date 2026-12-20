"""Outbound Discord Gateway v10 WebSocket client (zero inbound ports required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

import aiohttp

from edbridge.core.config import DiscordAppInterfaceConfig
from edbridge.interfaces.discord_app.interactions import DiscordInteractionHandler

logger = logging.getLogger(__name__)

# Discord Gateway Opcodes
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11


class DiscordGatewayClient:
    """Maintains an outbound Discord Gateway WebSocket and dispatches INTERACTION_CREATE events."""

    def __init__(
        self,
        config: DiscordAppInterfaceConfig,
        handler: DiscordInteractionHandler,
        session: aiohttp.ClientSession,
        *,
        gateway_url_override: str | None = None,
    ) -> None:
        self._config = config
        self._handler = handler
        self._session = session
        self._gateway_url_override = gateway_url_override
        self._stopping = False
        self._task: asyncio.Task[None] | None = None
        self._seq: int | None = None
        self._last_ack = True

    def start(self) -> asyncio.Task[None]:
        self._stopping = False
        self._task = asyncio.create_task(self._run_loop(), name="discord-gateway-client")
        return self._task

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _resolve_gateway_url(self) -> str:
        if self._gateway_url_override:
            return self._gateway_url_override
        api_base = self._config.api_base_url.rstrip("/")
        headers = {"Authorization": f"Bot {self._config.bot_token}"}
        async with self._session.get(f"{api_base}/gateway/bot", headers=headers) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(
                    f"Failed fetching Discord gateway URL (HTTP {resp.status}): {text}"
                )
            data = await resp.json()
            base_url = str(data.get("url") or "wss://gateway.discord.gg").rstrip("/")
            sep = "&" if "?" in base_url else "?"
            return f"{base_url}{sep}v=10&encoding=json"

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stopping:
            try:
                ws_url = await self._resolve_gateway_url()
                await self.run_single_session(ws_url)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Discord Gateway session error: %s (reconnecting in %.1fs)", exc, backoff
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 60.0)

    async def run_single_session(self, ws_url: str) -> None:
        """Connect once to ``ws_url``, run heartbeat + dispatch until closed or stopped."""
        hb_task: asyncio.Task[None] | None = None
        async with self._session.ws_connect(ws_url, heartbeat=None) as ws:
            try:
                async for msg in ws:
                    if self._stopping:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        frame = json.loads(msg.data)
                        op = frame.get("op")
                        if frame.get("s") is not None:
                            self._seq = int(frame["s"])
                        if op == OP_HELLO:
                            interval_ms = int(frame.get("d", {}).get("heartbeat_interval", 41250))
                            if hb_task is not None:
                                hb_task.cancel()
                            self._last_ack = True
                            hb_task = asyncio.create_task(
                                self._heartbeat_loop(ws, max(0.05, interval_ms / 1000.0))
                            )
                            await self._send_identify(ws)
                        elif op == OP_HEARTBEAT:
                            await ws.send_json({"op": OP_HEARTBEAT, "d": self._seq})
                        elif op == OP_HEARTBEAT_ACK:
                            self._last_ack = True
                        elif op in (OP_RECONNECT, OP_INVALID_SESSION):
                            logger.info("Discord Gateway requested reconnect (op=%s)", op)
                            break
                        elif op == OP_DISPATCH:
                            event_name = frame.get("t")
                            if event_name == "INTERACTION_CREATE" and isinstance(
                                frame.get("d"), dict
                            ):
                                await self._dispatch_interaction(frame["d"])
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
            finally:
                if hb_task is not None:
                    hb_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await hb_task

    async def _send_identify(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        payload = {
            "op": OP_IDENTIFY,
            "d": {
                "token": self._config.bot_token,
                "intents": 0,  # Zero privileged intents required for slash commands & buttons
                "properties": {
                    "os": "python",
                    "browser": "edbridge",
                    "device": "edbridge",
                },
            },
        }
        await ws.send_json(payload)

    async def _heartbeat_loop(
        self, ws: aiohttp.ClientWebSocketResponse, interval_seconds: float
    ) -> None:
        while not self._stopping:
            await asyncio.sleep(interval_seconds)
            if ws.closed:
                return
            await ws.send_json({"op": OP_HEARTBEAT, "d": self._seq})

    async def _dispatch_interaction(self, interaction: dict[str, Any]) -> None:
        iid = str(interaction.get("id") or "").strip()
        itoken = str(interaction.get("token") or "").strip()
        if not iid or not itoken:
            return
        try:
            callback_payload = await self._handler.handle(interaction)
        except Exception as exc:
            logger.exception("Error handling Discord interaction %s", iid)
            callback_payload = {
                "type": 4,
                "data": {"content": f"Internal bridge error: {exc}", "flags": 64},
            }
        api_base = self._config.api_base_url.rstrip("/")
        url = f"{api_base}/interactions/{iid}/{itoken}/callback"
        try:
            async with self._session.post(url, json=callback_payload) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.warning(
                        "Discord interaction callback failed (HTTP %s): %s", resp.status, body
                    )
        except Exception:
            logger.exception("Failed posting Discord interaction callback for %s", iid)
