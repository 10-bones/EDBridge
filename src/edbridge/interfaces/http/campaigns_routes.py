"""Campaign CRUD, projection, pause/resume, and manual trigger REST routes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    campaigns_for_route,
    campaigns_for_template,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    has_campaign_permission,
    visible_campaign_ids,
)
from edbridge.core.config import CampaignConfig


def register_campaigns_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    config_lock: asyncio.Lock,
    max_persist_body_bytes: int,
    max_trigger_body_bytes: int,
    resolve_user: Callable[[web.Request], Awaitable[User | None]],
    require: Callable[[web.Request, Role], Awaitable[User | web.Response]],
    read_bounded_json: Callable[..., Awaitable[tuple[dict[str, Any] | None, web.Response | None]]],
    save_and_reload: Callable[..., Awaitable[web.Response]],
    wait_ready_or_503: Callable[[], Awaitable[web.Response | None]],
    parse_strict_bool: Callable[[dict[str, Any], str, bool], tuple[bool, web.Response | None]],
    contains_env_interpolation: Callable[..., bool],
    project_campaign_for_user: Callable[..., dict[str, Any]],
    can_access_group_in_campaign: Callable[..., bool],
    can_access_formatter: Callable[..., bool],
    authorize_destination_groups: Callable[..., bool],
) -> None:
    """Register campaign management and trigger routes."""

    async def handle_list_campaigns(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        vis = set(visible_campaign_ids(user, cfg))
        camps = [
            project_campaign_for_user(
                user, {"campaign_id": cid, **camp.model_dump(mode="json")}, cfg
            )
            for cid, camp in cfg.campaigns.items()
            if user.is_admin() or cid in vis
        ]
        return web.json_response({"campaigns": camps})

    async def handle_put_campaign(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"].strip().replace(" ", "_")
        if not cid:
            return web.json_response({"error": "campaign_id required"}, status=400)
        body, err = await read_bounded_json(request, max_bytes=max_persist_body_bytes)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            camp = CampaignConfig.model_validate(body)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        dumped_camp = camp.model_dump(mode="json")
        merged_camp_payload: dict[str, Any] = dumped_camp
        affected_buffer_routes: list[str] = []
        prev_route_fps: dict[str, str] = {}

        def _authorize_campaign_put(fresh_user: User) -> web.Response | None:
            nonlocal merged_camp_payload, affected_buffer_routes, prev_route_fps
            cfg = bridge.config
            existing_camp = cfg.campaigns.get(cid)
            if fresh_user.is_admin():
                if existing_camp is not None:
                    targets_changed = set(camp.targets) != set(existing_camp.targets)
                    routes_diff = set(existing_camp.routes) ^ set(camp.routes)
                    if targets_changed:
                        affected_buffer_routes = sorted(
                            set(existing_camp.routes) | set(camp.routes)
                        )
                    elif routes_diff:
                        affected_buffer_routes = sorted(routes_diff)
                    prev_route_fps = {
                        rid: bridge.scheduler._binding_fingerprint(rid, cfg.routes[rid])
                        for rid in affected_buffer_routes
                        if rid in cfg.routes
                    }
                merged_camp_payload = dumped_camp
                return None
            if (
                contains_env_interpolation(cid)
                or contains_env_interpolation(body)
                or contains_env_interpolation(dumped_camp)
            ):
                return web.json_response(
                    {
                        "error": (
                            "Environment variable interpolation (${...}) is restricted to admins"
                        )
                    },
                    status=400,
                )
            if existing_camp is None or not has_campaign_permission(
                fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
            ):
                return web.json_response({"error": "Forbidden"}, status=403)
            # Non-admins cannot expand a campaign's authorized resource boundary
            # (no attaching targets, destinations, groups, enrichers, routes, or templates
            # that are not already granted to this campaign by an admin).
            if set(camp.targets) - set(existing_camp.targets):
                return web.json_response(
                    {"error": "Only admins may attach new targets to a campaign"}, status=403
                )
            if set(camp.destinations) - set(existing_camp.destinations):
                return web.json_response(
                    {"error": "Only admins may attach new destinations to a campaign"},
                    status=403,
                )
            if set(camp.destination_groups) - set(existing_camp.destination_groups):
                return web.json_response(
                    {"error": "Only admins may attach new destination groups to a campaign"},
                    status=403,
                )
            if set(camp.enrichers) - set(existing_camp.enrichers):
                return web.json_response(
                    {"error": "Only admins may add enrichers to a campaign allowlist"},
                    status=403,
                )
            if set(camp.routes) - set(existing_camp.routes) or set(camp.templates) - set(
                existing_camp.templates
            ):
                return web.json_response(
                    {"error": "Only admins may attach external routes or templates to a campaign"},
                    status=403,
                )
            # Merge against the authoritative campaign to preserve any bindings hidden by
            # projection so saving from a restricted view never deletes inaccessible bindings.
            hidden_targets = [
                tid
                for tid in existing_camp.targets
                if not can_access_target_with_permission(
                    fresh_user, tid, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
                )
            ]
            hidden_dests = [
                did
                for did in existing_camp.destinations
                if not can_access_destination_with_permission(
                    fresh_user, did, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
                )
            ]
            hidden_groups = [
                gid
                for gid in existing_camp.destination_groups
                if not can_access_group_in_campaign(
                    fresh_user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW
                )
            ]
            hidden_routes = [
                rid
                for rid in existing_camp.routes
                if rid not in cfg.routes
                or bridge.pipeline._find_campaign(rid, cfg.routes[rid])[0] != cid
            ]
            hidden_templates = [
                tid
                for tid in existing_camp.templates
                if tid not in cfg.templates or cid not in campaigns_for_template(cfg, tid)
            ]
            merged = dict(dumped_camp)
            merged["targets"] = list(dict.fromkeys([*camp.targets, *hidden_targets]))
            merged["destinations"] = list(dict.fromkeys([*camp.destinations, *hidden_dests]))
            merged["destination_groups"] = list(
                dict.fromkeys([*camp.destination_groups, *hidden_groups])
            )
            merged["routes"] = list(dict.fromkeys([*camp.routes, *hidden_routes]))
            merged["templates"] = list(dict.fromkeys([*camp.templates, *hidden_templates]))
            merged_camp_payload = merged
            targets_changed = set(merged["targets"]) != set(existing_camp.targets)
            routes_diff = set(existing_camp.routes) ^ set(merged["routes"])
            if targets_changed:
                affected_buffer_routes = sorted(
                    set(existing_camp.routes) | set(merged["routes"])
                )
            elif routes_diff:
                affected_buffer_routes = sorted(routes_diff)
            prev_route_fps = {
                rid: bridge.scheduler._binding_fingerprint(rid, cfg.routes[rid])
                for rid in affected_buffer_routes
                if rid in cfg.routes
            }
            return None

        async def _post_campaign_reload() -> None:
            for rid in affected_buffer_routes:
                new_route = bridge.config.routes.get(rid)
                if new_route is not None:
                    new_fp = bridge.scheduler._binding_fingerprint(rid, new_route)
                    if prev_route_fps.get(rid) == new_fp:
                        continue
                    await bridge.state.clear_buffered_events(rid, exclude_fingerprint=new_fp)
                else:
                    await bridge.state.clear_buffered_events(rid)

        return await save_and_reload(
            lambda raw: raw.setdefault("campaigns", {}).__setitem__(cid, merged_camp_payload),
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_campaign_put,
            after_reload=_post_campaign_reload,
        )

    async def handle_delete_campaign(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        cid = request.match_info["campaign_id"]
        return await save_and_reload(
            lambda raw: raw.setdefault("campaigns", {}).pop(cid, None),
            request=request,
            min_role=Role.ADMIN,
        )

    async def handle_pause_campaign(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"]
        async with config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_user(request)
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    camp = cfg.campaigns.get(cid)
                    if camp is None:
                        if not fresh_user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown campaign '{cid}'"}, status=404
                        )
                    if not fresh_user.is_admin() and not has_campaign_permission(
                        fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    paused: list[str] = []
                    for rid in camp.routes:
                        if not fresh_user.is_admin():
                            owners = set(campaigns_for_route(cfg, rid))
                            rcfg = cfg.routes.get(rid)
                            if rcfg is not None:
                                eff_cid, _ = pipeline._find_campaign(rid, rcfg)
                                if eff_cid:
                                    owners.add(eff_cid)
                            if not owners or not all(
                                has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.CAMPAIGN_MANAGE
                                )
                                or has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.ROUTE_MANAGE
                                )
                                for oc in owners
                            ):
                                continue
                        if scheduler.pause_route(rid):
                            paused.append(rid)
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        if paused:
            bridge.notify_stream_refresh(["routes"], reason=f"pause_campaign:{cid}")
        return web.json_response({"campaign_id": cid, "paused_routes": paused})

    async def handle_resume_campaign(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        cid = request.match_info["campaign_id"]
        async with config_lock:
            try:
                async with bridge.acquire_runtime_generation() as (
                    cfg,
                    pipeline,
                    scheduler,
                    _targets,
                    _tpl_ids,
                    _fmt_resolver,
                ):
                    fresh_user = await resolve_user(request)
                    if fresh_user is None:
                        return web.json_response({"error": "Unauthorized"}, status=401)
                    camp = cfg.campaigns.get(cid)
                    if camp is None:
                        if not fresh_user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown campaign '{cid}'"}, status=404
                        )
                    if not fresh_user.is_admin() and not has_campaign_permission(
                        fresh_user, cid, CampaignPermission.CAMPAIGN_MANAGE
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    resumed: list[str] = []
                    for rid in camp.routes:
                        if not fresh_user.is_admin():
                            owners = set(campaigns_for_route(cfg, rid))
                            rcfg = cfg.routes.get(rid)
                            if rcfg is not None:
                                eff_cid, _ = pipeline._find_campaign(rid, rcfg)
                                if eff_cid:
                                    owners.add(eff_cid)
                            if not owners or not all(
                                has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.CAMPAIGN_MANAGE
                                )
                                or has_campaign_permission(
                                    fresh_user, oc, CampaignPermission.ROUTE_MANAGE
                                )
                                for oc in owners
                            ):
                                continue
                        if scheduler.resume_route(rid):
                            resumed.append(rid)
            except RuntimeError:
                return web.json_response(
                    {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
                )
        if resumed:
            bridge.notify_stream_refresh(["routes"], reason=f"resume_campaign:{cid}")
        return web.json_response({"campaign_id": cid, "resumed_routes": resumed})

    async def handle_trigger_campaign(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        # Validate request shape BEFORE campaign lookup so invalid input cannot probe existence.
        body: dict[str, Any] = {}
        if request.can_read_body:
            parsed, err = await read_bounded_json(
                request, max_bytes=max_trigger_body_bytes, allow_empty=True
            )
            if err is not None or parsed is None:
                return err or web.json_response({"error": "Invalid JSON body"}, status=400)
            body = parsed
        dry_run, bool_err = parse_strict_bool(body, "dry_run", False)
        if bool_err is not None:
            return bool_err
        force, bool_err = parse_strict_bool(body, "force", True)
        if bool_err is not None:
            return bool_err

        cid = request.match_info["campaign_id"]
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                scheduler,
                _targets_reg,
                template_ids,
                _fmt_resolver,
            ):
                user = await require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                camp = cfg.campaigns.get(cid)
                if camp is None:
                    if not user.is_admin():
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response({"error": f"Unknown campaign '{cid}'"}, status=404)

                allow_poll_by_route: dict[str, bool] | None = {} if not user.is_admin() else None
                allowed_targets_by_route: dict[str, frozenset[str]] | None = (
                    {} if not user.is_admin() else None
                )
                if not user.is_admin():
                    req = (
                        CampaignPermission.CAMPAIGN_VIEW
                        if dry_run
                        else CampaignPermission.CARD_SEND
                    )
                    if not has_campaign_permission(user, cid, req):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    scoped_cids = [cid]
                    reg_formatters = set(pipeline._registry.formatters.keys())
                    caller_camp_targets = frozenset(
                        tid
                        for tid in camp.targets
                        if can_access_target_with_permission(
                            user, tid, cfg, req, campaign_ids=scoped_cids
                        )
                    )
                    for rid in camp.routes:
                        rcfg = cfg.routes.get(rid)
                        if rcfg is None:
                            continue
                        eff_cid, _eff_camp = pipeline._find_campaign(rid, rcfg)
                        if eff_cid != cid:
                            return web.json_response({"error": "Forbidden"}, status=403)
                        if not can_access_formatter(
                            user,
                            rcfg.formatter,
                            cfg,
                            template_ids,
                            registered_formatters=reg_formatters,
                            campaign_ids=scoped_cids,
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        if dry_run:
                            buffered_count = (
                                await bridge.state.count_buffered_events(rid)
                                if rcfg.mode == "event_driven"
                                else 0
                            )
                            poll_plan = scheduler.will_trigger_poll(
                                rcfg, buffered_count=buffered_count
                            )
                            uses_live_poll = bool(poll_plan)
                            assert allow_poll_by_route is not None
                            allow_poll_by_route[rid] = uses_live_poll
                            has_live_enr = any(
                                getattr(
                                    pipeline._registry.providers.get(ename), "preview_safe", False
                                )
                                is not True
                                for ename in rcfg.enrichers
                            )
                            if (uses_live_poll or has_live_enr) and not (
                                has_campaign_permission(user, cid, CampaignPermission.DATA_POLL)
                                or has_campaign_permission(
                                    user, cid, CampaignPermission.CARD_SEND
                                )
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                            if has_live_enr:
                                allowed_enr = set(camp.enrichers)
                                if not allowed_enr or any(
                                    getattr(
                                        pipeline._registry.providers.get(ename),
                                        "preview_safe",
                                        False,
                                    )
                                    is not True
                                    and ename not in allowed_enr
                                    for ename in rcfg.enrichers
                                ):
                                    return web.json_response({"error": "Forbidden"}, status=403)
                        for tid in (*rcfg.targets, *rcfg.poll_targets):
                            if not can_access_target_with_permission(
                                user, tid, cfg, req, campaign_ids=scoped_cids
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                        assert allowed_targets_by_route is not None
                        allowed_targets_by_route[rid] = caller_camp_targets
                        if not dry_run:
                            for did in rcfg.destinations:
                                if not can_access_destination_with_permission(
                                    user,
                                    did,
                                    cfg,
                                    CampaignPermission.CARD_SEND,
                                    campaign_ids=scoped_cids,
                                ):
                                    return web.json_response({"error": "Forbidden"}, status=403)
                            if not authorize_destination_groups(
                                user,
                                list(rcfg.destination_groups),
                                cfg,
                                CampaignPermission.CARD_SEND,
                                campaign_ids=scoped_cids,
                            ):
                                return web.json_response({"error": "Forbidden"}, status=403)
                results = await bridge.trigger_campaign(
                    cid,
                    force=force,
                    dry_run=dry_run,
                    triggered_by=user.username,
                    cfg_override=cfg,
                    scheduler_override=scheduler,
                    allow_poll_by_route=allow_poll_by_route,
                    allowed_targets_by_route=allowed_targets_by_route,
                )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )
        return web.json_response(
            {"campaign_id": cid, "results": [r.model_dump(mode="json") for r in results]}
        )

    app.router.add_get("/api/v1/campaigns", handle_list_campaigns)
    app.router.add_put("/api/v1/campaigns/{campaign_id}", handle_put_campaign)
    app.router.add_delete("/api/v1/campaigns/{campaign_id}", handle_delete_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/pause", handle_pause_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/resume", handle_resume_campaign)
    app.router.add_post("/api/v1/campaigns/{campaign_id}/trigger", handle_trigger_campaign)
