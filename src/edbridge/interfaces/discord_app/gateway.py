"""Outbound Discord Gateway v10 WebSocket client (zero inbound ports required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from edbridge.core.config import DiscordAppInterfaceConfig, OutboundNetworkPolicy
from edbridge.core.net import NetworkPolicyError, safe_request, validate_outbound_url
from edbridge.interfaces.discord_app.interactions import (
    CALLBACK_DEFERRED_CHANNEL_MESSAGE,
    FLAG_EPHEMERAL,
    DiscordInteractionHandler,
)

logger = logging.getLogger(__name__)

# Discord Gateway Opcodes
OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# Non-recoverable Discord Gateway close codes (RFC / Discord API docs)
_FATAL_CLOSE_CODES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})
# Recoverable close codes that invalidate the saved session and require fresh IDENTIFY (op=2)
_RESET_SESSION_CLOSE_CODES = frozenset({4007, 4009})


class _FatalGatewayError(RuntimeError):
    """Raised on unrecoverable Discord Gateway close codes to stop reconnect loops."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class DiscordGatewayClient:
    """Maintains an outbound Discord Gateway WebSocket and dispatches INTERACTION_CREATE events."""

    def __init__(
        self,
        config: DiscordAppInterfaceConfig,
        handler: DiscordInteractionHandler,
        session: aiohttp.ClientSession,
        *,
        gateway_url_override: str | None = None,
        network_policy: OutboundNetworkPolicy | None = None,
    ) -> None:
        self._config = config
        self._handler = handler
        self._session = session
        self._gateway_url_override = gateway_url_override
        self._network_policy = network_policy
        self._stopping = False
        self._task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[None]] = set()
        self._seq: int | None = None
        self._last_ack = True
        self._session_id: str | None = None
        self._resume_gateway_url: str | None = None
        self._ready_received = False

    def start(self) -> asyncio.Task[None]:
        self._stopping = False
        self._task = asyncio.create_task(self._run_loop(), name="discord-gateway-client")
        return self._task

    async def stop(self) -> None:
        self._stopping = True
        for t in list(self._inflight):
            t.cancel()
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
            self._inflight.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _validate_ws_url(self, ws_url: str) -> str:
        parts = urlsplit(ws_url.strip())
        scheme = parts.scheme.lower()
        if scheme not in ("ws", "wss"):
            raise NetworkPolicyError(f"Unsupported Discord Gateway scheme '{scheme}'")
        if self._network_policy is not None:
            mapped_scheme = "https" if scheme == "wss" else "http"
            mapped_url = urlunsplit(
                (mapped_scheme, parts.netloc, parts.path, parts.query, parts.fragment)
            )
            await validate_outbound_url(mapped_url, self._network_policy)
        return ws_url.strip()

    async def _resolve_gateway_url(self) -> str:
        if self._gateway_url_override:
            return await self._validate_ws_url(self._gateway_url_override)
        if self._resume_gateway_url and self._session_id:
            base_url = self._resume_gateway_url.rstrip("/")
            sep = "&" if "?" in base_url else "?"
            return await self._validate_ws_url(f"{base_url}{sep}v=10&encoding=json")
        api_base = self._config.api_base_url.rstrip("/")
        headers = {"Authorization": f"Bot {self._config.bot_token}"}
        async with safe_request(
            self._session,
            "GET",
            f"{api_base}/gateway/bot",
            policy=self._network_policy,
            headers=headers,
        ) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(
                    f"Failed fetching Discord gateway URL (HTTP {resp.status}): {text}"
                )
            data = await resp.json()
            base_url = str(data.get("url") or "wss://gateway.discord.gg").rstrip("/")
            sep = "&" if "?" in base_url else "?"
            return await self._validate_ws_url(f"{base_url}{sep}v=10&encoding=json")

    async def _run_loop(self) -> None:
        backoff = 1.0
        while not self._stopping:
            self._ready_received = False
            try:
                ws_url = await self._resolve_gateway_url()
                await self.run_single_session(ws_url)
                if self._stopping:
                    break
                if self._ready_received:
                    backoff = 1.0
                delay = backoff * random.uniform(0.75, 1.25)
                logger.info("Discord Gateway disconnected; reconnecting in %.1fs", delay)
                await asyncio.sleep(delay)
                backoff = min(backoff * 2.0, 60.0)
            except asyncio.CancelledError:
                raise
            except _FatalGatewayError as exc:
                logger.error(
                    "Discord Gateway received fatal close code %s (%s); halting reconnect loop",
                    exc.code,
                    exc,
                )
                self._session_id = None
                self._resume_gateway_url = None
                self._seq = None
                break
            except Exception as exc:
                delay = backoff * random.uniform(0.75, 1.25)
                logger.warning(
                    "Discord Gateway session error: %s (reconnecting in %.1fs)", exc, delay
                )
                await asyncio.sleep(delay)
                backoff = min(backoff * 2.0, 60.0)

    async def run_single_session(self, ws_url: str) -> None:
        """Connect once to ``ws_url``, run heartbeat + dispatch until closed or stopped."""
        validated_url = await self._validate_ws_url(ws_url)
        hb_task: asyncio.Task[None] | None = None
        close_code: int | None = None
        async with self._session.ws_connect(validated_url, heartbeat=None) as ws:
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
                            if self._session_id and self._seq is not None:
                                await self._send_resume(ws)
                            else:
                                self._seq = None
                                await self._send_identify(ws)
                        elif op == OP_HEARTBEAT:
                            await ws.send_json({"op": OP_HEARTBEAT, "d": self._seq})
                        elif op == OP_HEARTBEAT_ACK:
                            self._last_ack = True
                        elif op == OP_RECONNECT:
                            logger.info("Discord Gateway requested reconnect (op=7)")
                            break
                        elif op == OP_INVALID_SESSION:
                            resumable = bool(frame.get("d"))
                            logger.info(
                                "Discord Gateway invalid session (resumable=%s)", resumable
                            )
                            if not resumable:
                                self._session_id = None
                                self._resume_gateway_url = None
                                self._seq = None
                            break
                        elif op == OP_DISPATCH:
                            event_name = frame.get("t")
                            payload = frame.get("d")
                            if event_name == "READY" and isinstance(payload, dict):
                                self._ready_received = True
                                sid = str(payload.get("session_id") or "").strip()
                                if sid:
                                    self._session_id = sid
                                rurl = str(payload.get("resume_gateway_url") or "").strip()
                                if rurl:
                                    self._resume_gateway_url = rurl
                            elif event_name == "RESUMED":
                                self._ready_received = True
                            elif event_name == "INTERACTION_CREATE" and isinstance(payload, dict):
                                task = asyncio.create_task(
                                    self._dispatch_interaction(payload),
                                    name="discord-interaction-dispatch",
                                )
                                self._inflight.add(task)
                                task.add_done_callback(self._inflight.discard)
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    ):
                        if isinstance(msg.data, int):
                            close_code = msg.data
                        elif ws.close_code is not None:
                            close_code = int(ws.close_code)
                        break
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        break
            finally:
                if hb_task is not None:
                    hb_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await hb_task
                if self._inflight:
                    await asyncio.gather(*list(self._inflight), return_exceptions=True)
            if close_code is None and ws.close_code is not None:
                close_code = int(ws.close_code)
        if close_code in _FATAL_CLOSE_CODES:
            raise _FatalGatewayError(
                close_code, f"Discord closed gateway with fatal code {close_code}"
            )
        if close_code in _RESET_SESSION_CLOSE_CODES:
            logger.info(
                "Discord Gateway closed with code %s; clearing session state for fresh IDENTIFY",
                close_code,
            )
            self._session_id = None
            self._resume_gateway_url = None
            self._seq = None

    async def _send_resume(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        payload = {
            "op": OP_RESUME,
            "d": {
                "token": self._config.bot_token,
                "session_id": self._session_id,
                "seq": self._seq,
            },
        }
        await ws.send_json(payload)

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
            if not self._last_ack:
                logger.warning("Discord Gateway heartbeat ACK missed (zombie connection); closing")
                await ws.close(code=4000)
                return
            self._last_ack = False
            await ws.send_json({"op": OP_HEARTBEAT, "d": self._seq})

    async def _dispatch_interaction(self, interaction: dict[str, Any]) -> None:
        iid = str(interaction.get("id") or "").strip()
        itoken = str(interaction.get("token") or "").strip()
        if not iid or not itoken:
            return
        api_base = self._config.api_base_url.rstrip("/")
        app_id = str(interaction.get("application_id") or self._config.application_id or "").strip()
        use_deferred = bool(app_id) and self._handler.needs_defer(interaction)

        if use_deferred:
            ack_url = f"{api_base}/interactions/{iid}/{itoken}/callback"
            ack_payload = {
                "type": CALLBACK_DEFERRED_CHANNEL_MESSAGE,
                "data": {"flags": FLAG_EPHEMERAL},
            }
            try:
                async with safe_request(
                    self._session,
                    "POST",
                    ack_url,
                    policy=self._network_policy,
                    json=ack_payload,
                ) as resp:
                    if resp.status >= 400:
                        logger.warning(
                            "Discord deferred ACK failed (HTTP %s): %s",
                            resp.status,
                            await resp.text(),
                        )
                        use_deferred = False
            except Exception:
                logger.exception("Failed posting deferred ACK for Discord interaction %s", iid)
                use_deferred = False

        try:
            callback_payload = await self._handler.handle(interaction)
        except Exception as exc:
            logger.exception("Error handling Discord interaction %s", iid)
            callback_payload = {
                "type": 4,
                "data": {"content": f"Internal bridge error: {exc}", "flags": FLAG_EPHEMERAL},
            }

        if use_deferred:
            edit_url = f"{api_base}/webhooks/{app_id}/{itoken}/messages/@original"
            edit_data = (
                callback_payload.get("data")
                if isinstance(callback_payload.get("data"), dict)
                else {"content": "Done."}
            )
            edit_body = {k: v for k, v in edit_data.items() if k != "flags"}
            try:
                async with safe_request(
                    self._session,
                    "PATCH",
                    edit_url,
                    policy=self._network_policy,
                    json=edit_body,
                ) as resp:
                    if resp.status >= 400:
                        body = await resp.text()
                        logger.warning(
                            "Discord follow-up edit failed (HTTP %s): %s", resp.status, body
                        )
            except Exception:
                logger.exception("Failed editing deferred Discord interaction %s", iid)
            return

        url = f"{api_base}/interactions/{iid}/{itoken}/callback"
        try:
            async with safe_request(
                self._session,
                "POST",
                url,
                policy=self._network_policy,
                json=callback_payload,
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.warning(
                        "Discord interaction callback failed (HTTP %s): %s", resp.status, body
                    )
        except Exception:
            logger.exception("Failed posting Discord interaction callback for %s", iid)
