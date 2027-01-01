"""Delivery outbox REST routes (list, retry, reconcile, dismiss)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    can_access_delivery_item,
)
from edbridge.core.state import is_non_retryable_delivery

ResolveUserFn = Callable[[web.Request], Awaitable[User | None]]
RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]


def register_deliveries_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    resolve_user: ResolveUserFn,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
) -> None:
    """Register delivery outbox inspection and reconciliation routes."""

    def _can_manage_delivery(user: User, item: dict[str, Any], cfg: Any) -> bool:
        return can_access_delivery_item(user, item, cfg, CampaignPermission.CARD_SEND)

    async def handle_list_deliveries(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        raw_status = (request.query.get("status") or "pending,dead_letter,uncertain").strip()
        if raw_status == "all":
            statuses = None
        else:
            statuses = [s.strip() for s in raw_status.split(",") if s.strip()]
            if not statuses:
                return web.json_response(
                    {"error": "status must be 'all' or a comma-separated list of statuses"},
                    status=400,
                )
        route_id = (request.query.get("route_id") or "").strip() or None
        campaign_id = (request.query.get("campaign_id") or "").strip() or None
        destination_id = (request.query.get("destination_id") or "").strip() or None
        try:
            limit = max(1, min(200, int(request.query.get("limit", "50"))))
        except ValueError:
            limit = 50
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                _pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_user(request)
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                if user.is_admin():
                    raw_items = await bridge.list_delivery_outbox(
                        statuses=statuses,
                        route_id=route_id,
                        campaign_id=campaign_id,
                        destination_id=destination_id,
                        limit=limit,
                    )
                    counts = await bridge.refresh_outbox_counts()
                else:
                    def _can_view(it: dict[str, Any]) -> bool:
                        return can_access_delivery_item(
                            user, it, cfg, CampaignPermission.CAMPAIGN_VIEW
                        )

                    raw_items = await bridge.state.list_delivery_outbox_filtered(
                        predicate=_can_view,
                        statuses=statuses,
                        route_id=route_id,
                        campaign_id=campaign_id,
                        destination_id=destination_id,
                        limit=limit,
                    )
                    counts = await bridge.state.count_delivery_outbox_filtered(
                        predicate=_can_view,
                    )
                items = [
                    {**it, "non_retryable": is_non_retryable_delivery(it)} for it in raw_items
                ]
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"deliveries": items, "counts": counts})

    async def handle_retry_delivery(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        delivery_id = request.match_info["delivery_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                _pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_user(request)
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                item = await bridge.state.get_delivery_outbox_item(delivery_id)
                if item is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response(
                        {"error": f"Unknown delivery '{delivery_id}'"}, status=404
                    )
                if not _can_manage_delivery(user, item, cfg):
                    return web.json_response({"error": "Forbidden"}, status=403)
                auth_seq = int(item.get("seq") or 0)
                auth_status = str(item.get("status") or "")
                auth_lease_gen = int(item.get("lease_generation") or 0)
                result = await bridge.retry_delivery_now(
                    delivery_id,
                    expected_seq=auth_seq,
                    expected_status=auth_status,
                    expected_lease_generation=auth_lease_gen,
                )
                if result.get("conflict"):
                    return web.json_response(result, status=409)
                if result.get("non_retryable"):
                    return web.json_response(result, status=400)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response(result)

    async def handle_reconcile_delivery(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        delivery_id = request.match_info["delivery_id"]
        body, err = await read_json(request)
        if err is not None:
            return err
        assert body is not None
        action = str(body.get("action") or "").strip()
        if action not in ("resend", "mark_delivered"):
            return web.json_response(
                {"error": "action must be 'resend' or 'mark_delivered'"}, status=400
            )
        raw_ext_id = body.get("external_message_id")
        if raw_ext_id is not None and not isinstance(raw_ext_id, str):
            return web.json_response(
                {"error": "external_message_id must be a string"}, status=400
            )
        clean_ext_id = raw_ext_id.strip() if isinstance(raw_ext_id, str) else ""
        if clean_ext_id and action != "mark_delivered":
            return web.json_response(
                {"error": "external_message_id is only valid when action is 'mark_delivered'"},
                status=400,
            )
        try:
            async with bridge.acquire_runtime_generation():
                res = await require(request, Role.ADMIN)
                if isinstance(res, web.Response):
                    return res
                result = await bridge.reconcile_delivery(
                    delivery_id,
                    action,
                    external_message_id=clean_ext_id or None,
                )
        except KeyError:
            return web.json_response({"error": f"Unknown delivery '{delivery_id}'"}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        if result.get("conflict"):
            return web.json_response(result, status=409)
        from edbridge.interfaces.http.studio_routes import resolve_client_ip

        bridge.audit.record(
            "delivery.reconciled",
            actor=res.username,
            role=res.role.value,
            remote_ip=resolve_client_ip(request, bridge.config.interfaces.http.trusted_proxies),
            target=delivery_id,
            detail={"action": action, "outcome": result.get("outcome", "")},
        )
        return web.json_response(result)

    async def handle_dismiss_delivery(request: web.Request) -> web.Response:
        user = await resolve_user(request)
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        delivery_id = request.match_info["delivery_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                _pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await resolve_user(request)
                if user is None:
                    return web.json_response({"error": "Unauthorized"}, status=401)
                item = await bridge.state.get_delivery_outbox_item(delivery_id)
                if item is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response(
                        {"error": f"Unknown delivery '{delivery_id}'"}, status=404
                    )
                if not _can_manage_delivery(user, item, cfg):
                    return web.json_response({"error": "Forbidden"}, status=403)
                auth_seq = int(item.get("seq") or 0)
                auth_status = str(item.get("status") or "")
                auth_lease_gen = int(item.get("lease_generation") or 0)
                ok = await bridge.dismiss_delivery(
                    delivery_id,
                    expected_seq=auth_seq,
                    expected_status=auth_status,
                    expected_lease_generation=auth_lease_gen,
                )
                if not ok:
                    latest = await bridge.state.get_delivery_outbox_item(delivery_id)
                    if (
                        latest is None
                        or int(latest.get("seq") or 0) != auth_seq
                        or str(latest.get("status") or "") != auth_status
                        or int(latest.get("lease_generation") or 0) != auth_lease_gen
                    ):
                        return web.json_response(
                            {"error": "Delivery changed concurrently; refresh and retry"},
                            status=409,
                        )
                    if auth_status == "processing":
                        return web.json_response(
                            {
                                "error": (
                                    f"Delivery '{delivery_id}' is currently in flight (processing) "
                                    "and cannot be dismissed"
                                )
                            },
                            status=409,
                        )
                    return web.json_response(
                        {
                            "error": (
                                f"Delivery '{delivery_id}' is not pending, dead-letter, "
                                "or uncertain"
                            )
                        },
                        status=400,
                    )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"ok": True, "dismissed": delivery_id})

    app.router.add_get("/api/v1/deliveries", handle_list_deliveries)
    app.router.add_post("/api/v1/deliveries/{delivery_id}/retry", handle_retry_delivery)
    app.router.add_post("/api/v1/deliveries/{delivery_id}/reconcile", handle_reconcile_delivery)
    app.router.add_delete("/api/v1/deliveries/{delivery_id}", handle_dismiss_delivery)
