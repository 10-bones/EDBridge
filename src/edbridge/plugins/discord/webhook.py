"""Discord Webhook EventSink supporting create (POST) and update_or_create (PATCH)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import aiohttp

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import EventSink
from edbridge.core.manifest import DestinationFormatSpec
from edbridge.core.net import safe_request
from edbridge.core.permissions import PluginContext
from edbridge.plugins.discord.embeds import build_webhook_payload

logger = logging.getLogger(__name__)


def _build_webhook_patch_url(webhook_url: str, message_id: str) -> str:
    """Append ``/messages/<id>`` to the URL path while preserving query params (e.g. thread_id)."""
    parts = urlsplit(webhook_url)
    path = f"{parts.path.rstrip('/')}/messages/{quote(message_id, safe='')}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _extract_message_id(body: Any, fallback: str | None = None) -> str | None:
    """Extract a non-empty scalar message ID from a Discord JSON object response."""
    if not isinstance(body, dict):
        return fallback
    raw_id = body.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
        return fallback
    clean = str(raw_id).strip()
    return clean or fallback


def _build_webhook_post_url(webhook_url: str) -> str:
    """Ensure ``wait=true`` is present without duplicating it or mangling existing query params."""
    parts = urlsplit(webhook_url)
    query_pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "wait"]
    query_pairs.append(("wait", "true"))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rstrip("/"), urlencode(query_pairs), "")
    )


_MAX_INLINE_RETRY_AFTER = 5.0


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
            status, body, retry_after = await self._request(
                "PATCH", _build_webhook_patch_url(webhook_url, existing_id), payload, max_retries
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
                        "Failed deleting stale webhook posted_message entry before fallback POST "
                        "(destination=%s, update_key=%s)",
                        destination_id,
                        message.update_key,
                        exc_info=True,
                    )
                    return DeliveryReceipt(
                        destination_id=destination_id,
                        success=False,
                        error=(
                            "Discord PATCH returned 404 and clearing stale message ID failed: "
                            f"{exc}"
                        ),
                        operation="edit",
                    )
            else:
                return DeliveryReceipt(
                    destination_id=destination_id,
                    success=False,
                    error=f"Discord PATCH failed (HTTP {status}): {body}",
                    retry_after_seconds=retry_after,
                    operation="edit",
                )

        status, body, retry_after = await self._request(
            "POST", _build_webhook_post_url(webhook_url), payload, max_retries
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
                        "Discord webhook POST accepted (message_id=%s) but local message-ID "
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
                error=f"Discord POST outcome unknown (connection lost after send): {body}",
                disposition="uncertain",
                operation="create",
            )
        return DeliveryReceipt(
            destination_id=destination_id,
            success=False,
            error=f"Discord POST failed (HTTP {status}): {body}",
            retry_after_seconds=retry_after,
            operation="create",
        )

    async def query_format_spec(
        self, settings: dict[str, Any] | None = None
    ) -> DestinationFormatSpec | None:
        """Probe the Discord webhook endpoint to verify reachability and webhook identity."""
        url = str((settings or {}).get("webhook_url", "")).strip().rstrip("/")
        if not url:
            return None
        try:
            async with safe_request(
                self._session,
                "GET",
                url,
                policy=self._ctx.network_policy,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return None
                info = await resp.json()
        except Exception:
            return None
        hook_name = str(info.get("name") or "").strip() if isinstance(info, dict) else ""
        label = f"Discord · {hook_name}" if hook_name else "Discord Webhook Embed"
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
            notes=(
                f"Verified live Discord webhook '{hook_name}'. Embeds allow up to 25 fields "
                "and 6,000 total characters with PATCH updates."
                if hook_name
                else "Verified live Discord webhook (25 fields, 6,000 total chars)."
            ),
            source="queried",
        )

    async def _request(
        self, method: str, url: str, payload: dict[str, Any], max_retries: int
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
                                "Discord webhook %s accepted (HTTP %d) but reading response body "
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
                                "Discord rate limited for %.2fs (inline budget %.0fs); "
                                "handing off to durable retry scheduler",
                                retry_after,
                                _MAX_INLINE_RETRY_AFTER,
                            )
                            return last_status, last_body, last_retry_after
                        if attempt < max_retries:
                            logger.warning("Discord rate limited; sleeping %.2fs", retry_after)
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
