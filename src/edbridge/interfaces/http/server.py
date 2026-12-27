"""aiohttp-based HTTP Control API, realtime ingest endpoint, and Web Button UI."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from edbridge import __version__
from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    User,
    allowed_targets_for_user,
    campaigns_for_route,
    campaigns_for_template,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    has_campaign_permission,
    is_loopback_bind_host,
    validate_http_deployment_security,
    visible_campaign_ids,
)
from edbridge.core.events import InternalEvent
from edbridge.core.interfaces import AccessInterface
from edbridge.core.manifest import export_contract_json_schema
from edbridge.core.permissions import InterfaceContext
from edbridge.core.security import (
    HEADER_NONCE,
    HEADER_SESSION,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    HEADER_WEBHOOK_ID,
    HEADER_WEBHOOK_SIGNATURE,
    HEADER_WEBHOOK_TIMESTAMP,
)
from edbridge.interfaces.http.auth import extract_bearer_token
from edbridge.interfaces.http.studio_routes import register_studio_routes, resolve_request_user
from edbridge.interfaces.http.ui import CONTROL_UI_HTML

_STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)

_BRIDGE_KEY: web.AppKey[BridgeApp] = web.AppKey("bridge", BridgeApp)
_TOKEN_KEY: web.AppKey[str] = web.AppKey("api_token", str)


def create_web_app(
    bridge: BridgeApp, *, api_token: str = "", ui_enabled: bool = True
) -> web.Application:
    """Build the aiohttp Application wired strictly to BridgeApp."""

    @web.middleware
    async def _security_middleware(
        request: web.Request, handler: Any
    ) -> web.StreamResponse:
        # Block cross-origin browser CSRF on mutating control/studio endpoints
        if (
            request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and request.path.startswith("/api/v1/")
            and not request.path.startswith("/api/v1/ingest/")
        ):
            fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
            if fetch_site == "cross-site":
                return web.json_response(
                    {"error": "Cross-site mutating request rejected"}, status=403
                )
            origin = request.headers.get("Origin", "").strip()
            if origin:
                parsed = urlparse(origin)
                origin_scheme = (parsed.scheme or "").lower()
                origin_host = (parsed.netloc or "").lower()
                req_host = (request.host or "").lower()
                # Effective request scheme (trusting X-Forwarded-Proto only from trusted proxies)
                req_scheme = (request.scheme or "http").lower()
                if _is_trusted_proxy((request.remote or "").strip()):
                    fwd_proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
                    if fwd_proto in ("http", "https"):
                        req_scheme = fwd_proto
                # Reject opaque 'Origin: null', mismatched hosts, or scheme downgrades/mismatches
                if (
                    not origin_host
                    or not req_host
                    or origin_host != req_host
                    or origin_scheme != req_scheme
                ):
                    return web.json_response(
                        {"error": "Cross-origin mutating request rejected"}, status=403
                    )
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    # 35 MiB cap allows 25 MiB .ebpack archives sent raw, multipart, or base64-encoded JSON
    app = web.Application(middlewares=[_security_middleware], client_max_size=35 * 1024 * 1024)
    app[_BRIDGE_KEY] = bridge
    app[_TOKEN_KEY] = api_token

    def _effective_token() -> str:
        return bridge.config.interfaces.http.api_token or app[_TOKEN_KEY]

    async def _require_user(request: web.Request) -> User | web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        return user

    async def handle_ui(_: web.Request) -> web.Response:
        index_file = _STATIC_DIR / "index.html"
        if index_file.is_file():
            resp = web.Response(body=index_file.read_bytes(), content_type="text/html")
        else:
            resp = web.Response(text=CONTROL_UI_HTML, content_type="text/html")
        # Restrict embedded frames (such as sandboxed plugin editors) to same-origin assets
        resp.headers["Content-Security-Policy"] = "frame-src 'self';"
        return resp

    async def handle_asset(request: web.Request) -> web.Response:
        name = Path(request.match_info["filename"]).name
        asset_path = _STATIC_DIR / "assets" / name
        if not name or not asset_path.is_file():
            raise web.HTTPNotFound()
        ctype, _ = mimetypes.guess_type(name)
        return web.Response(
            body=asset_path.read_bytes(),
            content_type=ctype or "application/octet-stream",
        )

    async def handle_health(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        return web.json_response(await bridge.check_health())

    async def handle_status(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        await bridge.refresh_outbox_counts()
        return web.json_response(bridge.get_status())

    async def _wait_ready_or_503() -> web.Response | None:
        try:
            await bridge.wait_runtime_ready()
        except RuntimeError:
            return web.json_response({"error": "Service temporarily unavailable"}, status=503)
        return None

    async def handle_routes(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                scheduler,
                _targets,
                template_ids,
                _fmt_resolver,
            ):
                user = await _require_user(request)
                if isinstance(user, web.Response):
                    return user
                routes = scheduler.list_routes()
                if not user.is_admin():
                    vis = set(visible_campaign_ids(user, cfg))
                    projected: list[dict[str, Any]] = []
                    for r in routes:
                        rid = r["route_id"]
                        rcfg = cfg.routes.get(rid)
                        if rcfg is None:
                            continue
                        eff_cid, _ = pipeline._find_campaign(rid, rcfg)
                        # Strict single-campaign visibility: require authorized effective campaign.
                        if not eff_cid or eff_cid not in vis:
                            continue
                        if rcfg.formatter in template_ids and (
                            eff_cid not in set(campaigns_for_template(cfg, rcfg.formatter))
                        ):
                            continue
                        scope_cids = [eff_cid]
                        r_copy = dict(r)
                        r_copy["campaign_id"] = eff_cid
                        r_copy["targets"] = [
                            tid
                            for tid in (r_copy.get("targets") or [])
                            if can_access_target_with_permission(
                                user,
                                tid,
                                cfg,
                                CampaignPermission.CAMPAIGN_VIEW,
                                campaign_ids=scope_cids,
                            )
                        ]
                        r_copy["poll_targets"] = [
                            tid
                            for tid in (r_copy.get("poll_targets") or [])
                            if can_access_target_with_permission(
                                user,
                                tid,
                                cfg,
                                CampaignPermission.CAMPAIGN_VIEW,
                                campaign_ids=scope_cids,
                            )
                        ]
                        r_copy["destinations"] = [
                            did
                            for did in (r_copy.get("destinations") or [])
                            if can_access_destination_with_permission(
                                user,
                                did,
                                cfg,
                                CampaignPermission.CAMPAIGN_VIEW,
                                campaign_ids=scope_cids,
                            )
                        ]
                        r_copy["destination_groups"] = [
                            gid
                            for gid in (r_copy.get("destination_groups") or [])
                            if gid in cfg.destination_groups
                            and eff_cid in cfg.campaigns
                            and gid in cfg.campaigns[eff_cid].destination_groups
                            and all(
                                can_access_destination_with_permission(
                                    user,
                                    did,
                                    cfg,
                                    CampaignPermission.CAMPAIGN_VIEW,
                                    campaign_ids=scope_cids,
                                )
                                for did in cfg.destination_groups[gid].destinations
                            )
                        ]
                        projected.append(r_copy)
                    routes = projected
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"routes": routes})

    async def handle_trigger_route(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        # Validate request shape BEFORE resource lookup so invalid inputs cannot probe existence.
        body: dict[str, Any] = {}
        if request.can_read_body:
            if request.content_length is not None and request.content_length > 65536:
                return web.json_response({"error": "Request payload too large"}, status=413)
            raw_buf = bytearray()
            async for chunk in request.content.iter_chunked(16384):
                raw_buf.extend(chunk)
                if len(raw_buf) > 65536:
                    return web.json_response({"error": "Request payload too large"}, status=413)
            if raw_buf.strip():
                try:
                    parsed = json.loads(raw_buf.decode("utf-8"))
                except Exception:
                    return web.json_response({"error": "Invalid JSON body"}, status=400)
                if not isinstance(parsed, dict):
                    return web.json_response({"error": "JSON object body required"}, status=400)
                body = parsed
        raw_force = body.get("force", True)
        raw_dry_run = body.get("dry_run", False)
        if not isinstance(raw_force, bool) or not isinstance(raw_dry_run, bool):
            return web.json_response(
                {"error": "'force' and 'dry_run' must be JSON booleans"}, status=400
            )
        force = raw_force
        dry_run = raw_dry_run

        route_id = request.match_info["route_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                scheduler,
                _targets,
                template_ids,
                _fmt_resolver,
            ):
                user = await _require_user(request)
                if isinstance(user, web.Response):
                    return user
                route_cfg = cfg.routes.get(route_id)
                if route_cfg is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response({"error": f"Unknown route '{route_id}'"}, status=404)

                allow_poll = True
                caller_allowed_targets: frozenset[str] | None = None
                if not user.is_admin():
                    eff_cid, eff_camp = pipeline._find_campaign(route_id, route_cfg)
                    req_perm = (
                        CampaignPermission.CAMPAIGN_VIEW
                        if dry_run
                        else CampaignPermission.CARD_SEND
                    )
                    if (
                        not eff_cid
                        or eff_camp is None
                        or not has_campaign_permission(user, eff_cid, req_perm)
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    scoped_cids = [eff_cid]
                    # Verify template/formatter ownership on the effective campaign
                    if route_cfg.formatter in template_ids:
                        tpl_cids = set(campaigns_for_template(cfg, route_cfg.formatter))
                        if eff_cid not in tpl_cids:
                            return web.json_response({"error": "Forbidden"}, status=403)
                    elif route_cfg.formatter not in pipeline._registry.formatters:
                        return web.json_response({"error": "Forbidden"}, status=403)

                    # Derive dry-run polling auth from the scheduler's exact execution plan
                    if dry_run:
                        buffered_count = (
                            await bridge.state.count_buffered_events(route_id)
                            if route_cfg.mode == "event_driven"
                            else 0
                        )
                        poll_targets_plan = scheduler.will_trigger_poll(
                            route_cfg, buffered_count=buffered_count
                        )
                        uses_live_poll = bool(poll_targets_plan)
                        allow_poll = uses_live_poll
                        has_live_enricher = any(
                            getattr(
                                pipeline._registry.providers.get(ename), "preview_safe", False
                            )
                            is not True
                            for ename in route_cfg.enrichers
                        )
                        if (uses_live_poll or has_live_enricher) and not (
                            has_campaign_permission(user, eff_cid, CampaignPermission.DATA_POLL)
                            or has_campaign_permission(
                                user, eff_cid, CampaignPermission.CARD_SEND
                            )
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        if has_live_enricher:
                            allowed_enr = set(eff_camp.enrichers)
                            if not allowed_enr or any(
                                getattr(
                                    pipeline._registry.providers.get(ename), "preview_safe", False
                                )
                                is not True
                                and ename not in allowed_enr
                                for ename in route_cfg.enrichers
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)

                    for tid in (*route_cfg.targets, *route_cfg.poll_targets):
                        if not can_access_target_with_permission(
                            user, tid, cfg, req_perm, campaign_ids=scoped_cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                    caller_allowed_targets = frozenset(
                        tid
                        for tid in eff_camp.targets
                        if can_access_target_with_permission(
                            user, tid, cfg, req_perm, campaign_ids=scoped_cids
                        )
                    )
                    if not dry_run:
                        for did in route_cfg.destinations:
                            if not can_access_destination_with_permission(
                                user,
                                did,
                                cfg,
                                CampaignPermission.CARD_SEND,
                                campaign_ids=scoped_cids,
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                        for gid in route_cfg.destination_groups:
                            grp = cfg.destination_groups.get(gid)
                            if (
                                grp is None
                                or gid not in eff_camp.destination_groups
                                or any(
                                    not can_access_destination_with_permission(
                                        user,
                                        did,
                                        cfg,
                                        CampaignPermission.CARD_SEND,
                                        campaign_ids=scoped_cids,
                                    )
                                    for did in grp.destinations
                                )
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                try:
                    result = await bridge.trigger_route(
                        route_id,
                        force=force,
                        dry_run=dry_run,
                        triggered_by=user.username,
                        scheduler_override=scheduler,
                        allow_poll=allow_poll,
                        allowed_targets_override=caller_allowed_targets,
                    )
                except KeyError as exc:
                    return web.json_response({"error": str(exc)}, status=404)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response(result.model_dump(mode="json"))

    async def handle_pause_route(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        route_id = request.match_info["route_id"]
        async with bridge.config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_request_user(request, bridge, _effective_token())
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    if not fresh_user.is_admin():
                        cids = set(campaigns_for_route(cfg, route_id))
                        rcfg = cfg.routes.get(route_id)
                        if rcfg is not None:
                            eff_cid, _ = pipeline._find_campaign(route_id, rcfg)
                            if eff_cid:
                                cids.add(eff_cid)
                        if not cids or not all(
                            has_campaign_permission(
                                fresh_user, cid, CampaignPermission.ROUTE_MANAGE
                            )
                            for cid in cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                    if not scheduler.pause_route(route_id):
                        return web.json_response(
                            {"error": f"Unknown route '{route_id}'"}, status=404
                        )
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        bridge.notify_stream_refresh(["routes"], reason=f"pause:{route_id}")
        return web.json_response({"route_id": route_id, "paused": True})

    async def handle_resume_route(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        route_id = request.match_info["route_id"]
        async with bridge.config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_request_user(request, bridge, _effective_token())
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    if not fresh_user.is_admin():
                        cids = set(campaigns_for_route(cfg, route_id))
                        rcfg = cfg.routes.get(route_id)
                        if rcfg is not None:
                            eff_cid, _ = pipeline._find_campaign(route_id, rcfg)
                            if eff_cid:
                                cids.add(eff_cid)
                        if not cids or not all(
                            has_campaign_permission(
                                fresh_user, cid, CampaignPermission.ROUTE_MANAGE
                            )
                            for cid in cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                    if not scheduler.resume_route(route_id):
                        return web.json_response(
                            {"error": f"Unknown route '{route_id}'"}, status=404
                        )
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        bridge.notify_stream_refresh(["routes"], reason=f"resume:{route_id}")
        return web.json_response({"route_id": route_id, "paused": False})

    async def handle_targets(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, targets_reg, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        targets = [
            {
                "target_id": t.target_id,
                "plugin": t.plugin,
                "enabled": t.enabled,
                "tags": t.tags,
                "auto": bool(t.metadata.get("auto", False)),
                "label": t.metadata.get("label") or t.target_id,
            }
            for t in targets_reg.list_all()
        ]
        if not user.is_admin():
            allowed = allowed_targets_for_user(user, cfg)
            targets = [t for t in targets if t["target_id"] in allowed]
        return web.json_response({"targets": targets})

    async def handle_timers(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        timers = bridge.list_timers()
        if not user.is_admin():
            vis = set(visible_campaign_ids(user, bridge.config))
            timers = [
                t
                for t in timers
                if t.get("owner_id") == "scheduler"
                and set(campaigns_for_route(bridge.config, str(t.get("name") or ""))).intersection(
                    vis
                )
            ]
        return web.json_response({"timers": timers})

    async def handle_fire_timer(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        if not user.is_admin():
            return web.json_response({"error": "Forbidden"}, status=403)
        timer_id = request.match_info["timer_id"]
        fired = await bridge.fire_timer(timer_id)
        if not fired:
            return web.json_response({"error": f"Unknown timer '{timer_id}'"}, status=404)
        return web.json_response({"timer_id": timer_id, "fired": True})

    async def handle_history(request: web.Request) -> web.Response:
        user = await _require_user(request)
        if isinstance(user, web.Response):
            return user
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            return web.json_response({"error": "Invalid limit parameter"}, status=400)
        route_id = request.query.get("route_id")
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                _targets,
                _template_ids,
                _fmt_resolver,
            ):
                user = await _require_user(request)
                if isinstance(user, web.Response):
                    return user
                req_limit = max(1, min(limit, 500))
                fetch_limit = req_limit if user.is_admin() else 500
                rows = await bridge.get_run_history(limit=fetch_limit, route_id=route_id)
                if not user.is_admin():
                    vis = set(visible_campaign_ids(user, cfg))
                    filtered_rows = []
                    for r in rows:
                        recorded_cid = r.get("campaign_id")
                        if not isinstance(recorded_cid, str) or not recorded_cid:
                            continue
                        if recorded_cid not in vis:
                            continue
                        raw_targets = r.get("targets_json")
                        if not isinstance(raw_targets, str):
                            continue
                        try:
                            parsed_targets = json.loads(raw_targets)
                        except Exception:
                            continue
                        if not isinstance(parsed_targets, list) or not all(
                            isinstance(t, str) for t in parsed_targets
                        ):
                            continue
                        row_targets = [t for t in parsed_targets if t]
                        if row_targets:
                            if not all(
                                can_access_target_with_permission(
                                    user,
                                    tid,
                                    cfg,
                                    CampaignPermission.CAMPAIGN_VIEW,
                                    campaign_ids=[recorded_cid],
                                )
                                for tid in row_targets
                            ):
                                continue
                        else:
                            membership = user.memberships.get(recorded_cid)
                            if membership is not None and membership.allowed_targets is not None:
                                rcfg = cfg.routes.get(r["route_id"])
                                if rcfg is None:
                                    continue
                                if (rcfg.targets or rcfg.poll_targets) and not all(
                                    can_access_target_with_permission(
                                        user,
                                        tid,
                                        cfg,
                                        CampaignPermission.CAMPAIGN_VIEW,
                                        campaign_ids=[recorded_cid],
                                    )
                                    for tid in (*rcfg.targets, *rcfg.poll_targets)
                                ):
                                    continue
                        filtered_rows.append(r)
                    rows = filtered_rows[:req_limit]
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response({"history": rows})

    # --- Realtime ingress endpoints (domain-agnostic + CloudEvents 1.0 + Standard Webhooks) ---

    _LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

    def _is_loopback_ip(remote_ip: str) -> bool:
        clean = (remote_ip or "").strip()
        if not clean:
            return False
        if clean in _LOOPBACK_HOSTS:
            return True
        import ipaddress

        try:
            addr = ipaddress.ip_address(clean.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            return addr.is_loopback
        except ValueError:
            return False

    def _is_trusted_proxy(remote_ip: str) -> bool:
        if not remote_ip:
            return False
        import ipaddress

        try:
            addr = ipaddress.ip_address(remote_ip.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
        except ValueError:
            return False
        for entry in bridge.config.interfaces.http.trusted_proxies:
            raw = entry.strip()
            if not raw:
                continue
            try:
                net = ipaddress.ip_network(raw, strict=False)
                if addr.version == net.version and addr in net:
                    return True
            except ValueError:
                continue
        return False

    def _require_remote_tls(request: web.Request) -> web.Response | None:
        if not bridge.config.interfaces.http.require_tls_for_remote_ingest:
            return None
        remote_ip = (request.remote or "").strip()
        from_trusted_proxy = _is_trusted_proxy(remote_ip)

        if from_trusted_proxy:
            # Never exempt a proxied request using client-spoofable X-Forwarded-For loopback;
            # require TLS either directly or terminated by the trusted reverse proxy.
            forwarded_proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
            if request.secure or forwarded_proto == "https":
                return None
            # If the proxy is co-located on loopback, allow direct local clients that carry
            # no reverse-proxy forwarding headers at all.
            has_proxy_headers = any(
                request.headers.get(h, "").strip()
                for h in ("X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "Forwarded")
            )
            if _is_loopback_ip(remote_ip) and not has_proxy_headers:
                return None
        else:
            if _is_loopback_ip(remote_ip) or request.secure:
                return None

        return web.json_response(
            {
                "error": (
                    "TLS (HTTPS) is required for non-localhost ingest requests "
                    "(configure a TLS reverse proxy in interfaces.http.trusted_proxies or set "
                    "interfaces.http.require_tls_for_remote_ingest: false)"
                )
            },
            status=403,
        )

    def _try_parse_cloudevents(
        request: web.Request, raw_body: bytes
    ) -> list[InternalEvent] | None:
        """Parse CNCF CloudEvents 1.0 in Binary, Structured, or Batch HTTP content mode."""
        if request.headers.get("ce-specversion", "").strip() == "1.0":
            import base64

            ctype = (request.content_type or "").lower()
            env: dict[str, Any] = {}
            for hk, hv in request.headers.items():
                lk = hk.lower()
                if lk.startswith("ce-") and len(lk) > 3:
                    env[lk[3:]] = hv.strip()
            env["specversion"] = "1.0"
            if ctype:
                env["datacontenttype"] = ctype
            if raw_body:
                parsed_json: Any = None
                if not ctype or "json" in ctype:
                    try:
                        parsed_json = json.loads(raw_body.decode("utf-8"))
                    except Exception:
                        parsed_json = None
                if parsed_json is not None:
                    env["data"] = parsed_json
                else:
                    try:
                        env["data"] = {"raw": raw_body.decode("utf-8")}
                    except UnicodeDecodeError:
                        env["data_base64"] = base64.b64encode(raw_body).decode("ascii")
            else:
                env["data"] = {}
            return [InternalEvent.from_cloudevent(env)]

        ctype = (request.content_type or "").lower()
        if ctype == "application/cloudevents-batch+json":
            items = json.loads(raw_body.decode("utf-8"))
            if not isinstance(items, list):
                raise ValueError("CloudEvents batch payload must be a JSON array")
            return [InternalEvent.from_cloudevent(item) for item in items]

        if ctype == "application/cloudevents+json":
            item = json.loads(raw_body.decode("utf-8"))
            if not isinstance(item, dict):
                raise ValueError("CloudEvent payload must be a JSON object")
            return [InternalEvent.from_cloudevent(item)]

        return None

    async def handle_ingest_ping(request: web.Request) -> web.Response:
        if denied := _require_remote_tls(request):
            return denied
        source = request.query.get("source") or None
        token = extract_bearer_token(request)
        target = bridge.targets.find_by_ingest_token(source, token)
        if target is None:
            return web.json_response(
                {"error": "Unauthorized"},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return web.json_response(
            {
                "ok": True,
                "protocol_version": 1,
                "version": __version__,
                "target_id": target.target_id,
                "source": target.plugin,
                "signed_sessions_supported": True,
                "cloudevents_specversion": "1.0",
                "standard_webhooks_supported": True,
                "require_signed_session": bool(target.settings.get("require_signed_session")),
            }
        )

    async def handle_ingest_handshake(request: web.Request) -> web.Response:
        if denied := _require_remote_tls(request):
            return denied
        source = request.query.get("source") or None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and body.get("source"):
                    source = str(body["source"]).strip() or source
            except Exception:
                pass
        token = extract_bearer_token(request)
        try:
            session_info = bridge.ingest_handshake(source, token)
        except PermissionError as exc:
            return web.json_response(
                {"error": str(exc)},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return web.json_response(session_info)

    async def handle_ingest_events(request: web.Request) -> web.Response:
        if denied := _require_remote_tls(request):
            return denied
        raw_body = await request.read()
        try:
            cloudevents = _try_parse_cloudevents(request, raw_body)
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid CloudEvents 1.0 request: {exc}"}, status=400
            )

        payload: dict[str, Any] | None = None
        if cloudevents is None:
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except Exception:
                return web.json_response({"error": "Invalid JSON body"}, status=400)
            if (
                isinstance(parsed, dict)
                and parsed.get("specversion") == "1.0"
                and "events" not in parsed
            ):
                try:
                    cloudevents = [InternalEvent.from_cloudevent(parsed)]
                except ValueError as exc:
                    return web.json_response({"error": str(exc)}, status=400)
            elif isinstance(parsed, dict):
                payload = parsed
            else:
                return web.json_response({"error": "Payload must be a JSON object"}, status=400)

        session_id = request.headers.get(HEADER_SESSION, "").strip()
        if session_id:
            try:
                result = await bridge.ingest_signed_events(
                    session_id=session_id,
                    raw_body=raw_body,
                    payload=payload,
                    timestamp_str=request.headers.get(HEADER_TIMESTAMP, "").strip(),
                    nonce=request.headers.get(HEADER_NONCE, "").strip(),
                    signature=request.headers.get(HEADER_SIGNATURE, "").strip(),
                    webhook_id=request.headers.get(HEADER_WEBHOOK_ID, "").strip(),
                    webhook_timestamp=request.headers.get(HEADER_WEBHOOK_TIMESTAMP, "").strip(),
                    webhook_signature=request.headers.get(HEADER_WEBHOOK_SIGNATURE, "").strip(),
                    cloudevents=cloudevents,
                )
            except PermissionError as exc:
                return web.json_response(
                    {"error": str(exc)},
                    status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            except KeyError as exc:
                return web.json_response({"error": str(exc)}, status=404)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            return web.json_response(result)

        token = extract_bearer_token(request)
        if cloudevents is not None:
            try:
                result = await bridge.ingest_cloudevents(
                    source_type=request.query.get("source") or None,
                    token=token,
                    events=cloudevents,
                )
            except PermissionError as exc:
                return web.json_response(
                    {"error": str(exc)},
                    status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            return web.json_response(result)

        assert payload is not None
        source = str(payload.get("source") or "").strip()
        if not source:
            target = bridge.targets.find_by_ingest_token(None, token)
            if target is not None:
                source = target.plugin
        if not source:
            return web.json_response(
                {"error": "Missing required 'source' field in ingest payload"}, status=400
            )
        try:
            result = await bridge.ingest_events(source, token, payload)
        except PermissionError as exc:
            return web.json_response(
                {"error": str(exc)},
                status=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(result)

    async def handle_manifest_schema(_: web.Request) -> web.Response:
        return web.json_response(export_contract_json_schema("manifest"))

    async def handle_event_schema(_: web.Request) -> web.Response:
        return web.json_response(export_contract_json_schema("event"))

    async def handle_message_schema(_: web.Request) -> web.Response:
        return web.json_response(export_contract_json_schema("message"))

    from edbridge.core.net import safe_request
    from edbridge.interfaces.discord_app.interactions import (
        CALLBACK_DEFERRED_CHANNEL_MESSAGE,
        FLAG_EPHEMERAL,
        DiscordInteractionHandler,
        verify_discord_signature,
    )

    discord_handler = DiscordInteractionHandler(bridge)
    discord_followup_tasks: set[asyncio.Task[None]] = set()

    async def _cleanup_discord_tasks(_app: web.Application) -> None:
        if not discord_followup_tasks:
            return
        pending = list(discord_followup_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    app.on_cleanup.append(_cleanup_discord_tasks)

    async def _finish_deferred_discord_interaction(
        payload: dict[str, Any], *, api_base: str, app_id: str, token: str
    ) -> None:
        iid = str(payload.get("id") or "")
        try:
            callback_payload = await discord_handler.handle(payload, already_recorded=True)
        except Exception as exc:
            logger.exception("Error handling deferred Discord HTTP interaction %s", iid)
            callback_payload = {
                "type": 4,
                "data": {"content": f"Internal bridge error: {exc}", "flags": FLAG_EPHEMERAL},
            }
        edit_url = f"{api_base.rstrip('/')}/webhooks/{app_id}/{token}/messages/@original"
        edit_data = (
            callback_payload.get("data")
            if isinstance(callback_payload.get("data"), dict)
            else {"content": "Done."}
        )
        edit_body = {k: v for k, v in edit_data.items() if k != "flags"}
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                safe_request(
                    session,
                    "PATCH",
                    edit_url,
                    policy=bridge.config.effective_network_policy(),
                    json=edit_body,
                ) as resp,
            ):
                if resp.status >= 400:
                    body = await resp.text()
                    logger.warning(
                        "Discord HTTP deferred follow-up edit failed (HTTP %s): %s",
                        resp.status,
                        body,
                    )
        except Exception:
            logger.exception("Failed patching deferred Discord HTTP interaction %s", iid)

    async def handle_discord_interactions(request: web.Request) -> web.Response:
        """Ed25519-verified Discord Interactions HTTP endpoint (v2.1)."""
        dcfg = bridge.config.interfaces.discord_app
        if not dcfg.enabled or dcfg.mode != "http" or not dcfg.public_key.strip():
            return web.json_response(
                {"error": "Discord App HTTP interactions interface is not enabled"}, status=404
            )
        raw_body = await request.read()
        sig = request.headers.get("X-Signature-Ed25519", "")
        ts = request.headers.get("X-Signature-Timestamp", "")
        if not verify_discord_signature(dcfg.public_key, ts, raw_body, sig):
            return web.Response(text="Invalid request signature", status=401)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Payload must be a JSON object")
        except Exception as exc:
            return web.json_response({"error": f"Invalid interaction JSON: {exc}"}, status=400)

        app_id = str(payload.get("application_id") or dcfg.application_id or "").strip()
        itoken = str(payload.get("token") or "").strip()
        if app_id and itoken and discord_handler.needs_defer(payload):
            if not discord_handler.claim_interaction_id(payload):
                return web.json_response(
                    {
                        "type": 4,
                        "data": {
                            "content": "Duplicate or replayed Discord interaction ignored.",
                            "flags": FLAG_EPHEMERAL,
                        },
                    }
                )
            task = asyncio.create_task(
                _finish_deferred_discord_interaction(
                    payload,
                    api_base=dcfg.api_base_url,
                    app_id=app_id,
                    token=itoken,
                ),
                name="discord-http-deferred-followup",
            )
            discord_followup_tasks.add(task)
            task.add_done_callback(discord_followup_tasks.discard)
            return web.json_response(
                {
                    "type": CALLBACK_DEFERRED_CHANNEL_MESSAGE,
                    "data": {"flags": FLAG_EPHEMERAL},
                }
            )

        response_data = await discord_handler.handle(payload)
        return web.json_response(response_data)

    if ui_enabled:
        app.router.add_get("/", handle_ui)
    app.router.add_get("/api/v1/health", handle_health)
    app.router.add_get("/api/v1/status", handle_status)
    app.router.add_get("/api/v1/routes", handle_routes)
    app.router.add_post("/api/v1/routes/{route_id}/trigger", handle_trigger_route)
    app.router.add_post("/api/v1/routes/{route_id}/pause", handle_pause_route)
    app.router.add_post("/api/v1/routes/{route_id}/resume", handle_resume_route)
    app.router.add_get("/api/v1/targets", handle_targets)
    app.router.add_get("/api/v1/timers", handle_timers)
    app.router.add_post("/api/v1/timers/{timer_id}/fire", handle_fire_timer)
    app.router.add_get("/api/v1/history", handle_history)
    app.router.add_get("/api/v1/ingest/ping", handle_ingest_ping)
    app.router.add_post("/api/v1/ingest/handshake", handle_ingest_handshake)
    app.router.add_post("/api/v1/ingest/events", handle_ingest_events)
    app.router.add_get("/api/v1/schemas/plugin-manifest.json", handle_manifest_schema)
    app.router.add_get("/api/v1/schemas/event.json", handle_event_schema)
    app.router.add_get("/api/v1/schemas/message.json", handle_message_schema)
    app.router.add_post("/discord/interactions", handle_discord_interactions)
    register_studio_routes(app, bridge, api_token)
    if ui_enabled:
        app.router.add_get("/assets/{filename}", handle_asset)
    return app


_is_loopback_bind_host = is_loopback_bind_host


class HttpControlInterface(AccessInterface):
    """Lifecycle wrapper running the aiohttp server inside BridgeApp."""

    interface_id = "http"

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        api_token: str = "",
        ui_enabled: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.api_token = api_token
        self.ui_enabled = ui_enabled
        self._runner: web.AppRunner | None = None
        self._app_ref: BridgeApp | None = None

    async def start(self, ctx: InterfaceContext) -> None:
        http_cfg = ctx.app.config.interfaces.http
        eff_token = (http_cfg.api_token or self.api_token or "").strip()
        has_admin = await ctx.app.auth.has_any_admin()
        setup_token_configured = bool(os.environ.get("EDBRIDGE_SETUP_TOKEN", "").strip())
        validate_http_deployment_security(
            host=self.host,
            auth_mode=http_cfg.auth_mode,
            api_token=eff_token,
            has_admin=has_admin,
            setup_token_configured=setup_token_configured,
        )
        web_app = create_web_app(ctx.app, api_token=self.api_token, ui_enabled=self.ui_enabled)
        self._runner = web.AppRunner(web_app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        self._app_ref = ctx.app
        ctx.app.set_active_http_listener(self.host, fallback_api_token=self.api_token)
        ctx.logger.info("HTTP control interface listening on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._app_ref is not None:
            self._app_ref.set_active_http_listener(None)
            self._app_ref = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
