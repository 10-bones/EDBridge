"""Delivery outbox dispatcher, retry, reconciliation, and dismiss mixin for BridgeApp."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from edbridge.core.state import validate_external_message_id

logger = logging.getLogger("edbridge.core.app")


class AppDeliveriesMixin:
    """Outbox retry loop, best-effort cache helpers, retry, reconcile, and dismiss."""

    def _start_core_timers(self) -> None:
        # Always run the outbox dispatcher timer when runtime sources are active, even when
        # delivery_retry_enabled is False: queued first attempts (e.g. an update serialized behind
        # an in-flight update or delayed by Retry-After) must still be dispatched, while retries
        # (attempts >= 1) are filtered out unless delivery_retry_enabled is True.
        self.timers.cancel_owner("core.delivery")
        self.timers.spawn_interval(
            "core.delivery",
            "delivery_retry",
            15.0,
            self._delivery_retry_tick,
            run_immediately=False,
            overlap_policy="skip",
            metadata={"purpose": "delivery_retry_worker"},
        )
        # Strictly opt-in background update checks (Core release + signed Pack catalogs).
        self.timers.cancel_owner("core.updates")
        if self.config.app.update_check_enabled:
            interval_s = max(3600.0, float(self.config.app.update_check_interval_hours) * 3600.0)
            self.timers.spawn_interval(
                "core.updates",
                "background_update_check",
                interval_s,
                self._background_update_check_tick,
                run_immediately=True,
                overlap_policy="skip",
                metadata={"purpose": "opt_in_update_check"},
            )

    def _wake_delivery_dispatcher(self) -> None:
        """Immediately schedule a background outbox drain when a serialized update completes."""
        if not self._sources_started or self._reload_lock.locked():
            return
        self._delivery_wake_pending = True
        if self._delivery_wake_task is not None and not self._delivery_wake_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._delivery_wake_task = loop.create_task(
            self._run_delivery_wake(), name="core.delivery.wake"
        )

    async def _run_delivery_wake(self) -> None:
        try:
            while self._delivery_wake_pending and self._sources_started:
                self._delivery_wake_pending = False
                if self._reload_lock.locked():
                    return
                summary = await self.process_delivery_retries()
                if summary["processed"] == 0:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Delivery wake-up dispatch failed", exc_info=True)

    async def _delivery_retry_tick(self) -> None:
        if self._reload_lock.locked():
            return
        await self.process_delivery_retries()
        now_mono = time.monotonic()
        if now_mono - self._last_prune_monotonic >= 3600.0:
            self._last_prune_monotonic = now_mono
            try:
                await self.state.prune_old_records()
            except Exception:
                logger.debug("Periodic SQLite retention prune failed", exc_info=True)

    async def refresh_outbox_counts(self) -> dict[str, int]:
        self._outbox_counts = await self.state.count_delivery_outbox()
        return dict(self._outbox_counts)

    async def _purge_finished_deliveries_best_effort(self, keep_recent: int = 100) -> None:
        try:
            await self.state.purge_finished_deliveries(keep_recent=keep_recent)
        except Exception:
            logger.warning("Post-commit delivery outbox purge failed", exc_info=True)

    async def _refresh_outbox_counts_best_effort(self) -> None:
        try:
            await self.refresh_outbox_counts()
        except Exception:
            logger.debug("Post-commit outbox count refresh failed", exc_info=True)

    async def _get_delivery_outbox_item_best_effort(
        self,
        delivery_id: str,
        *,
        fallback: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        try:
            return await self.state.get_delivery_outbox_item(delivery_id)
        except Exception:
            logger.warning(
                "Post-commit outbox read-back failed for delivery '%s'",
                delivery_id,
                exc_info=True,
            )
            return fallback

    async def _get_posted_message_best_effort(
        self, destination_id: str, update_key: str
    ) -> tuple[bool, str | None]:
        try:
            return True, await self.state.get_posted_message(destination_id, update_key)
        except Exception:
            logger.warning(
                "Post-commit posted_messages read-back failed (destination=%s, update_key=%s)",
                destination_id,
                update_key,
                exc_info=True,
            )
            return False, None

    @staticmethod
    def _fallback_status_from_receipt(
        receipt: Any, default_status: str
    ) -> str:
        if receipt is None:
            return default_status
        if getattr(receipt, "superseded", False):
            return "dismissed"
        if getattr(receipt, "success", False):
            return "delivered"
        disp = getattr(receipt, "disposition", None)
        if disp == "uncertain":
            return "uncertain"
        if disp == "dead_lettered":
            return "dead_letter"
        if disp == "retry_queued":
            return "pending"
        return default_status

    async def list_delivery_outbox(
        self,
        *,
        statuses: list[str] | None = None,
        route_id: str | None = None,
        campaign_id: str | None = None,
        destination_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        items = await self.state.list_delivery_outbox(
            statuses=statuses,
            route_id=route_id,
            campaign_id=campaign_id,
            destination_id=destination_id,
            limit=limit,
        )
        await self.refresh_outbox_counts()
        return items

    async def process_delivery_retries(
        self,
        *,
        limit: int = 20,
        stale_after_seconds: float = 300.0,
        now_iso: str | None = None,
    ) -> dict[str, int]:
        """Send due outbox rows through the pipeline's single sender in bounded batches."""
        recovered = await self.state.recover_stale_processing_deliveries(
            stale_after_seconds=stale_after_seconds,
            now_iso=now_iso,
            active_delivery_ids=set(self._active_deliveries),
        )
        if recovered:
            logger.warning("Recovered %d stale processing outbox deliveries", recovered)

        summary = {
            "processed": 0,
            "delivered": 0,
            "rescheduled": 0,
            "dead_lettered": 0,
            "superseded": 0,
        }
        first_attempts_only = not self.config.app.delivery_retry_enabled
        max_concurrency = 5
        remaining = max(0, int(limit))
        while remaining > 0:
            due = await self.state.claim_due_deliveries(
                now_iso=now_iso,
                limit=min(remaining, max_concurrency),
                lease_seconds=stale_after_seconds,
                first_attempts_only=first_attempts_only,
            )
            if not due:
                break
            remaining -= len(due)
            receipts = await asyncio.gather(*(self.pipeline.send_claimed(item) for item in due))
            for receipt in receipts:
                summary["processed"] += 1
                if receipt.superseded:
                    summary["superseded"] += 1
                elif receipt.success:
                    summary["delivered"] += 1
                    self.audit.record_delivery_outcome("delivered")
                elif receipt.disposition == "uncertain":
                    self.audit.record_delivery_outcome("uncertain")
                elif receipt.disposition == "dead_lettered":
                    summary["dead_lettered"] += 1
                    self.audit.record_delivery_outcome("failed")
                elif receipt.disposition == "retry_queued":
                    summary["rescheduled"] += 1
                    self.audit.record_delivery_outcome("failed")
                else:
                    self.audit.record_delivery_outcome("failed")

        if summary["delivered"] > 0:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        if summary["processed"] > 0 or recovered > 0:
            self.notify_stream_refresh(["status", "deliveries"], reason="delivery_retry")
        return summary

    async def retry_delivery_now(
        self,
        delivery_id: str,
        *,
        lease_seconds: float = 300.0,
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Manually send a ``pending`` or ``dead_letter`` outbox row right now.

        ``uncertain`` rows are never resent automatically: the operator must verify the
        destination and call :meth:`reconcile_delivery` (``resend`` or ``mark_delivered``).
        """
        item, prev_status = await self.state.claim_delivery_for_retry(
            delivery_id,
            lease_seconds=lease_seconds,
            expected_seq=expected_seq,
            expected_status=expected_status,
            expected_lease_generation=expected_lease_generation,
        )
        if prev_status == "stale_conflict":
            return {
                "ok": False,
                "conflict": True,
                "error": "Delivery changed concurrently; refresh and retry",
                "receipt": None,
            }
        if item is None:
            if (
                expected_seq is not None
                or expected_status is not None
                or expected_lease_generation is not None
            ):
                return {
                    "ok": False,
                    "conflict": True,
                    "error": "Delivery changed concurrently; refresh and retry",
                    "receipt": None,
                }
            raise KeyError(f"Unknown delivery '{delivery_id}'")
        if prev_status == "non_retryable":
            return {
                "ok": False,
                "non_retryable": True,
                "error": (
                    "This diagnostic dead-letter record is not retryable; "
                    "fix the template or payload and dismiss it"
                ),
                "item": item,
                "receipt": None,
            }
        if prev_status is None:
            result: dict[str, Any] = {
                "ok": item["status"] == "delivered",
                "item": item,
                "receipt": None,
            }
            if item["status"] == "uncertain":
                result["error"] = (
                    "Delivery outcome is uncertain. Check the destination, then reconcile it "
                    "with 'resend' or 'mark_delivered'."
                )
            return result
        receipt = await self.pipeline.send_claimed(item)
        if receipt.success:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        fallback_item = {
            **item,
            "status": self._fallback_status_from_receipt(receipt, str(item["status"])),
        }
        readback = await self._get_delivery_outbox_item_best_effort(
            delivery_id, fallback=fallback_item
        )
        if (
            readback is None
            or int(readback.get("seq") or 0) != int(item.get("seq") or 0)
            or str(readback.get("campaign_id") or "") != str(item.get("campaign_id") or "")
            or str(readback.get("route_id") or "") != str(item.get("route_id") or "")
        ):
            readback = fallback_item
        return {
            "ok": receipt.success,
            "item": readback,
            "receipt": receipt.model_dump(mode="json"),
        }

    async def reconcile_delivery(
        self,
        delivery_id: str,
        action: str,
        *,
        external_message_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an ``uncertain`` delivery after the operator checked the destination.

        ``resend`` re-queues and immediately sends it; ``mark_delivered`` records it as sent
        and optionally binds a verified ``external_message_id`` for future ``update_or_create``
        PATCH updates.
        """
        if action not in ("resend", "mark_delivered"):
            raise ValueError("action must be 'resend' or 'mark_delivered'")
        clean_ext_id = validate_external_message_id(external_message_id)
        if clean_ext_id and action != "mark_delivered":
            raise ValueError("external_message_id is only valid when action is 'mark_delivered'")
        existing = await self.state.get_delivery_outbox_item(delivery_id)
        if existing is None:
            raise KeyError(f"Unknown delivery '{delivery_id}'")
        new_status = await self.state.reconcile_uncertain_delivery(
            delivery_id,
            action,
            external_message_id=clean_ext_id,
        )
        if new_status is None:
            await self._refresh_outbox_counts_best_effort()
            return {
                "ok": False,
                "conflict": True,
                "outcome": "conflict",
                "item": existing,
                "error": f"Delivery is '{existing['status']}', not 'uncertain'",
            }
        receipt_obj = None
        receipt: dict[str, Any] | None = None
        if new_status == "pending":
            claimed = await self.state.claim_due_deliveries(delivery_ids=[delivery_id], limit=1)
            if claimed:
                receipt_obj = await self.pipeline.send_claimed(claimed[0])
                receipt = receipt_obj.model_dump(mode="json")
        await self._refresh_outbox_counts_best_effort()
        expected_status = self._fallback_status_from_receipt(receipt_obj, str(new_status))
        fallback_item = {**existing, "status": expected_status}
        item = await self._get_delivery_outbox_item_best_effort(
            delivery_id, fallback=fallback_item
        )
        final_status = str(item["status"]) if item is not None else expected_status

        if final_status == "delivered":
            resp: dict[str, Any] = {
                "ok": True,
                "outcome": "delivered",
                "superseded": False,
                "item": item,
                "receipt": receipt,
            }
            if clean_ext_id:
                target_item = item or existing
                if target_item and target_item.get("update_key"):
                    ok_read, bound = await self._get_posted_message_best_effort(
                        str(target_item["destination_id"]), str(target_item["update_key"])
                    )
                    if ok_read:
                        if bound == clean_ext_id:
                            resp["external_message_id"] = bound
                            resp["external_message_id_bound"] = True
                        else:
                            resp["external_message_id_bound"] = False
                    else:
                        resp["external_message_id_bound"] = None
                else:
                    resp["external_message_id_bound"] = False
            return resp
        if final_status == "dismissed":
            return {
                "ok": True,
                "outcome": "superseded",
                "superseded": True,
                "item": item,
                "receipt": receipt,
            }
        if final_status == "pending" and receipt_obj is None:
            return {
                "ok": True,
                "outcome": "queued",
                "superseded": False,
                "item": item,
                "receipt": None,
            }
        if final_status == "pending":
            return {
                "ok": False,
                "outcome": "retry_queued",
                "superseded": False,
                "error": (
                    (receipt_obj.error if receipt_obj else None)
                    or "Resend failed; delivery re-queued for retry"
                ),
                "item": item,
                "receipt": receipt,
            }
        if final_status == "uncertain":
            return {
                "ok": False,
                "outcome": "uncertain",
                "superseded": False,
                "error": (
                    (receipt_obj.error if receipt_obj else None)
                    or "Delivery outcome remains uncertain"
                ),
                "item": item,
                "receipt": receipt,
            }
        return {
            "ok": False,
            "outcome": final_status,
            "superseded": False,
            "error": (receipt_obj.error if receipt_obj else None) or f"Delivery {final_status}",
            "item": item,
            "receipt": receipt,
        }

    async def dismiss_delivery(
        self,
        delivery_id: str,
        *,
        expected_seq: int | None = None,
        expected_status: str | None = None,
        expected_lease_generation: int | None = None,
    ) -> bool:
        ok = await self.state.dismiss_delivery(
            delivery_id,
            expected_seq=expected_seq,
            expected_status=expected_status,
            expected_lease_generation=expected_lease_generation,
        )
        if ok:
            await self._purge_finished_deliveries_best_effort(keep_recent=100)
        await self._refresh_outbox_counts_best_effort()
        if ok:
            self.notify_stream_refresh(["status", "deliveries"], reason="delivery_dismissed")
        return ok

    # --- Actions ---
