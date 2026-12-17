"""Discord Webhook EventSink supporting create (POST) and update_or_create (PATCH)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import EventSink
from edbridge.core.permissions import PluginContext
from edbridge.plugins.discord.embeds import build_webhook_payload

logger = logging.getLogger(__name__)


class DiscordWebhookSink(EventSink):
    """Posts or edits Discord webhook embeds with rate-limit and retry handling."""

    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        webhook_url = str(settings.get("webhook_url", "")).strip().rstrip("/")
        if not webhook_url:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Missing 'webhook_url' setting",
            )

        payload = build_webhook_payload(
            message,
            username=settings.get("username"),
            avatar_url=settings.get("avatar_url"),
        )
        max_retries = int(settings.get("max_retries", 3))

        existing_id: str | None = None
        if message.post_mode == "update_or_create" and message.update_key:
            existing_id = await self._ctx.state.get_posted_message(
                destination_id, message.update_key
            )

        if existing_id:
            status, body = await self._request(
                "PATCH", f"{webhook_url}/messages/{existing_id}", payload, max_retries
            )
            if 200 <= status < 300:
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_message_id=str(body.get("id", existing_id)),
                    updated=True,
                )
            if status == 404 and message.update_key:
                # Message was deleted in Discord; recreate below
                await self._ctx.state.delete_posted_message(destination_id, message.update_key)
            else:
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=False,
                    error=f"Discord PATCH failed (HTTP {status}): {body}",
                )

        sep = "&" if "?" in webhook_url else "?"
        status, body = await self._request(
            "POST", f"{webhook_url}{sep}wait=true", payload, max_retries
        )
        if 200 <= status < 300:
            msg_id = str(body.get("id", "")) if isinstance(body, dict) else None
            if msg_id and message.post_mode == "update_or_create" and message.update_key:
                await self._ctx.state.set_posted_message(destination_id, message.update_key, msg_id)
            return DeliveryReceipt(
                destination_id=destination_id,
                success=True,
                external_message_id=msg_id or None,
                updated=False,
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=False,
            error=f"Discord POST failed (HTTP {status}): {body}",
        )

    async def _request(
        self, method: str, url: str, payload: dict[str, Any], max_retries: int
    ) -> tuple[int, Any]:
        last_status = 0
        last_body: Any = None
        for attempt in range(max_retries + 1):
            try:
                async with self._session.request(method, url, json=payload) as resp:
                    last_status = resp.status
                    text = await resp.text()
                    try:
                        last_body = await resp.json() if text else {}
                    except Exception:
                        last_body = {"raw": text}

                    if resp.status == 429 and attempt < max_retries:
                        retry_after = 1.0
                        if isinstance(last_body, dict) and "retry_after" in last_body:
                            retry_after = float(last_body["retry_after"])
                        elif "Retry-After" in resp.headers:
                            retry_after = float(resp.headers["Retry-After"])
                        logger.warning("Discord rate limited; sleeping %.2fs", retry_after)
                        await asyncio.sleep(min(retry_after, 60.0))
                        continue

                    if resp.status >= 500 and attempt < max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue

                    # Preemptive bucket respect if 0 remaining
                    if resp.headers.get("X-RateLimit-Remaining") == "0":
                        reset_after = resp.headers.get("X-RateLimit-Reset-After")
                        if reset_after:
                            with contextlib.suppress(ValueError):
                                await asyncio.sleep(min(float(reset_after), 5.0))
                    return last_status, last_body
            except aiohttp.ClientError as exc:
                last_body = {"error": str(exc)}
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                return 0, last_body
        return last_status, last_body
