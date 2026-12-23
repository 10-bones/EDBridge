"""Discord App / Bot EventSink supporting embeds, PATCH live updates, and interactive buttons."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any
from urllib.parse import quote

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import EventSink
from edbridge.core.manifest import DestinationFormatSpec
from edbridge.core.net import safe_request
from edbridge.core.permissions import PluginContext
from edbridge.plugins.discord.embeds import build_app_message_payload

logger = logging.getLogger(__name__)

DEFAULT_DISCORD_API_BASE = "https://discord.com/api/v10"
_MAX_INLINE_RETRY_AFTER = 5.0


def _extract_message_id(body: Any, fallback: str | None = None) -> str | None:
    """Extract a non-empty scalar message ID from a Discord JSON object response."""
    if not isinstance(body, dict):
        return fallback
    raw_id = body.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
        return fallback
    clean = str(raw_id).strip()
    return clean or fallback


def _parse_retry_after(body: Any, headers: Any) -> float:
    raw: Any = None
    if isinstance(body, dict) and "retry_after" in body:
        raw = body["retry_after"]
    elif "Retry-After" in headers:
        raw = headers["Retry-After"]
    try:
        val = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        val = 1.0
    return max(0.1, val)


class DiscordAppSink(EventSink):
    """Posts or edits Discord channel messages via a Bot token with interactive button rows."""

    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    def _resolve_token(self, settings: dict[str, Any]) -> str:
        tok = str(settings.get("bot_token") or "").strip()
        if not tok:
            tok = str(self._ctx.settings.get("bot_token") or "").strip()
        return tok

    def _resolve_api_base(self, settings: dict[str, Any]) -> str:
        base = str(
            settings.get("api_base_url")
            or self._ctx.settings.get("api_base_url")
            or DEFAULT_DISCORD_API_BASE
        ).strip()
        return base.rstrip("/")

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        channel_id = str(settings.get("channel_id") or "").strip()
        bot_token = self._resolve_token(settings)
        if not channel_id:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Missing 'channel_id' setting",
            )
        if not bot_token:
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error="Missing 'bot_token' setting (set on destination or discord plugin)",
            )

        api_base = self._resolve_api_base(settings)
        headers = {
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": "EDBridge-DiscordApp (https://github.com/10-bones/EDBridge, 1.0)",
        }
        max_retries = int(settings.get("max_retries", 3))

        existing_id: str | None = None
        if message.post_mode == "update_or_create" and message.update_key:
            existing_id = await self._ctx.state.get_posted_message(
                destination_id, message.update_key
            )

        if existing_id:
            patch_payload = build_app_message_payload(message, include_empty_components=True)
            patch_url = (
                f"{api_base}/channels/{quote(channel_id, safe='')}"
                f"/messages/{quote(existing_id, safe='')}"
            )
            status, body, retry_after = await self._request(
                "PATCH",
                patch_url,
                patch_payload,
                headers,
                max_retries,
            )
            if 200 <= status < 300:
                msg_id = _extract_message_id(body, existing_id)
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=True,
                    external_message_id=msg_id,
                    updated=True,
                    disposition="accepted",
                    operation="edit",
                )
            if status == 404 and message.update_key:
                # Message was deleted in Discord; clear the cached message ID durably BEFORE
                # falling back to POST so cancellation/crash recovery never mistakes the POST
                # for a repeatable PATCH.
                try:
                    await self._ctx.state.delete_posted_message(destination_id, message.update_key)
                except Exception as exc:
                    logger.warning(
                        "Failed deleting stale Discord App posted_message entry before fallback "
                        "POST (destination=%s, update_key=%s)",
                        destination_id,
                        message.update_key,
                        exc_info=True,
                    )
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=(
                            "Discord App PATCH returned 404 and clearing stale message ID "
                            f"failed: {exc}"
                        ),
                        operation="edit",
                    )
            else:
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=False,
                    error=f"Discord App PATCH failed (HTTP {status}): {body}",
                    retry_after_seconds=retry_after,
                    operation="edit",
                )

        post_payload = build_app_message_payload(message, include_empty_components=False)
        status, body, retry_after = await self._request(
            "POST",
            f"{api_base}/channels/{quote(channel_id, safe='')}/messages",
            post_payload,
            headers,
            max_retries,
        )
        if 200 <= status < 300:
            msg_id = _extract_message_id(body)
            if msg_id and message.post_mode == "update_or_create" and message.update_key:
                try:
                    await self._ctx.state.set_posted_message(
                        destination_id, message.update_key, msg_id
                    )
                except Exception:
                    logger.warning(
                        "Discord App POST accepted (message_id=%s) but local message-ID "
                        "persistence failed (destination=%s, update_key=%s)",
                        msg_id,
                        destination_id,
                        message.update_key,
                        exc_info=True,
                    )
            return DeliveryReceipt(
                destination_id=destination_id,
                success=True,
                external_message_id=msg_id or None,
                updated=False,
                disposition="accepted",
                operation="create",
            )
        if status == 0 and isinstance(body, dict) and body.get("_ambiguous"):
            return DeliveryReceipt(
                destination_id=destination_id,
                success=False,
                error=f"Discord App POST outcome unknown (connection lost after send): {body}",
                disposition="uncertain",
                operation="create",
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=False,
            error=f"Discord App POST failed (HTTP {status}): {body}",
            retry_after_seconds=retry_after,
            operation="create",
        )

    async def query_format_spec(
        self, settings: dict[str, Any] | None = None
    ) -> DestinationFormatSpec | None:
        """Probe Discord channel metadata via Bot token to verify permissions & channel name."""
        cfg = settings or {}
        channel_id = str(cfg.get("channel_id") or "").strip()
        bot_token = self._resolve_token(cfg)
        if not channel_id or not bot_token:
            return None
        api_base = self._resolve_api_base(cfg)
        headers = {"Authorization": f"Bot {bot_token}"}
        try:
            async with safe_request(
                self._session,
                "GET",
                f"{api_base}/channels/{quote(channel_id, safe='')}",
                policy=self._ctx.network_policy,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return None
                info = await resp.json()
        except Exception:
            return None
        chan_name = str(info.get("name") or "").strip() if isinstance(info, dict) else ""
        label = f"Discord App · #{chan_name}" if chan_name else "Discord App Message"
        return DestinationFormatSpec(
            display_name=label,
            markup="discord_markdown",
            preview_style="embed",
            max_title_chars=256,
            max_body_chars=4096,
            max_total_chars=6000,
            recommended_body_chars=1800,
            max_fields=25,
            max_field_name_chars=256,
            max_field_value_chars=1024,
            max_footer_chars=2048,
            supports_color=True,
            supports_inline_fields=True,
            supports_links=True,
            supports_media=True,
            max_media_items=1,
            supports_update=True,
            supports_tags=True,
            supports_actions=True,
            max_actions=25,
            max_action_label_chars=80,
            notes=(
                f"Verified Discord App channel '#{chan_name}'. Supports embeds, PATCH updates, "
                "and up to 25 interactive action buttons (5 rows × 5)."
                if chan_name
                else "Verified Discord App channel with interactive action buttons."
            ),
            source="queried",
        )

    async def _request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        max_retries: int,
    ) -> tuple[int, Any, float | None]:
        last_status = 0
        last_body: Any = None
        last_retry_after: float | None = None
        inline_slept = 0.0
        for attempt in range(max_retries + 1):
            try:
                async with safe_request(
                    self._session,
                    method,
                    url,
                    policy=self._ctx.network_policy,
                    headers=headers,
                    json=payload,
                ) as resp:
                    last_status = resp.status
                    if 200 <= resp.status < 300:
                        # External server already accepted this mutation; isolate response body
                        # decoding so a body-read timeout/disconnect NEVER triggers a retry.
                        try:
                            text = await resp.text()
                            try:
                                last_body = await resp.json() if text else {}
                            except Exception:
                                last_body = {"raw": text}
                        except Exception as exc:
                            logger.warning(
                                "Discord App %s accepted (HTTP %d) but reading response body "
                                "failed (%s); treating as accepted without retrying",
                                method,
                                resp.status,
                                exc or type(exc).__name__,
                            )
                            last_body = {}
                        if resp.headers.get("X-RateLimit-Remaining") == "0":
                            reset_after = resp.headers.get("X-RateLimit-Reset-After")
                            if reset_after:
                                with contextlib.suppress(ValueError):
                                    await asyncio.sleep(
                                        min(float(reset_after), _MAX_INLINE_RETRY_AFTER)
                                    )
                        return last_status, last_body, None

                    try:
                        text = await resp.text()
                        try:
                            last_body = await resp.json() if text else {}
                        except Exception:
                            last_body = {"raw": text}
                    except Exception:
                        last_body = {}

                    if resp.status == 429:
                        retry_after = _parse_retry_after(last_body, resp.headers)
                        last_retry_after = retry_after
                        if retry_after > _MAX_INLINE_RETRY_AFTER or (
                            inline_slept + retry_after > _MAX_INLINE_RETRY_AFTER
                        ):
                            logger.warning(
                                "Discord App rate limited for %.2fs (inline budget %.0fs); "
                                "handing off to durable retry scheduler",
                                retry_after,
                                _MAX_INLINE_RETRY_AFTER,
                            )
                            return last_status, last_body, last_retry_after
                        if attempt < max_retries:
                            logger.warning("Discord App rate limited; sleeping %.2fs", retry_after)
                            await asyncio.sleep(retry_after)
                            inline_slept += retry_after
                            continue
                        return last_status, last_body, last_retry_after

                    if resp.status >= 500 and attempt < max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue

                    return last_status, last_body, None
            except (aiohttp.ClientError, TimeoutError) as exc:
                last_body = {"error": str(exc) or type(exc).__name__}
                if method == "POST" and not isinstance(exc, aiohttp.ClientConnectorError):
                    # The request may already have reached Discord; re-POSTing could duplicate
                    # the message, so report the outcome as ambiguous instead of retrying.
                    last_body["_ambiguous"] = True
                    return 0, last_body, None
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                return 0, last_body, last_retry_after
        return last_status, last_body, last_retry_after
