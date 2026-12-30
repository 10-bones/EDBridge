"""Report templates, preview, enrich, and route dry-run simulation REST routes."""

from __future__ import annotations

import asyncio
import time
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
    can_access_destination,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    has_campaign_permission,
    visible_campaign_ids,
)
from edbridge.core.config import RouteEntryConfig
from edbridge.core.events import InternalEvent, TriggerMode
from edbridge.core.pipeline import _sanitize_error_text
from edbridge.core.templates import ReportTemplate, TemplateBudgetExceededError, preview_template


def register_templates_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    config_lock: asyncio.Lock,
    max_persist_body_bytes: int,
    max_simulate_body_bytes: int,
    resolve_user: Callable[[web.Request], Awaitable[User | None]],
    require: Callable[[web.Request, Role], Awaitable[User | web.Response]],
    read_bounded_json: Callable[..., Awaitable[tuple[dict[str, Any] | None, web.Response | None]]],
    save_and_reload: Callable[..., Awaitable[web.Response]],
    wait_ready_or_503: Callable[[], Awaitable[web.Response | None]],
    parse_strict_bool: Callable[[dict[str, Any], str, bool], tuple[bool, web.Response | None]],
    contains_env_interpolation: Callable[..., bool],
    can_access_formatter: Callable[..., bool],
    authorize_destination_groups: Callable[..., bool],
    check_live_enrichers_allowed: Callable[..., web.Response | None],
) -> None:
    """Register template CRUD, preview, live enrich, and route simulator routes."""

    async def handle_list_templates(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        tpls = {k: v.model_dump(mode="json") for k, v in bridge.templates.items()}
        if not user.is_admin():
            vis = set(visible_campaign_ids(user, cfg))
            tpls = {
                k: v
                for k, v in tpls.items()
                if set(campaigns_for_template(cfg, k)).intersection(vis)
            }
        return web.json_response({"templates": tpls})

    async def handle_put_template(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        tid = request.match_info["template_id"]
        body, err = await read_bounded_json(request, max_bytes=max_persist_body_bytes)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            tpl = ReportTemplate.model_validate({**body, "template_id": tid})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        dumped_tpl = tpl.model_dump(mode="json")

        def _authorize_template(fresh_user: User) -> web.Response | None:
            # Never allow a template ID to collide with a registered plugin formatter
            if tid in bridge._plugin_formatter_names:
                return web.json_response(
                    {"error": f"Template ID '{tid}' conflicts with a registered plugin formatter"},
                    status=409,
                )
            if fresh_user.is_admin():
                return None
            if (
                contains_env_interpolation(tid)
                or contains_env_interpolation(body)
                or contains_env_interpolation(dumped_tpl)
            ):
                return web.json_response(
                    {
                        "error": (
                            "Environment variable interpolation (${...}) is restricted to admins"
                        )
                    },
                    status=400,
                )
            cfg = bridge.config
            exists = tid in cfg.templates
            req = CampaignPermission.CARD_EDIT if exists else CampaignPermission.CARD_CREATE
            existing_cids = set(campaigns_for_template(cfg, tid))
            # Include any campaign owning a route that already references this formatter ID
            # (prevents hijacking dangling references on creation).
            for rid, rcfg in cfg.routes.items():
                if rcfg.formatter == tid:
                    r_owners = set(campaigns_for_route(cfg, rid))
                    eff_r_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
                    if eff_r_cid:
                        r_owners.add(eff_r_cid)
                    if not r_owners:
                        return web.json_response(
                            {"error": "Template ID is referenced by a global route"},
                            status=403,
                        )
                    existing_cids.update(r_owners)
            if exists or existing_cids:
                if not existing_cids or not all(
                    has_campaign_permission(fresh_user, c, req) for c in existing_cids
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for existing template"},
                        status=403,
                    )
                if (
                    not tpl.campaign_id
                    or tpl.campaign_id not in cfg.campaigns
                    or not has_campaign_permission(fresh_user, tpl.campaign_id, req)
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for target campaign"},
                        status=403,
                    )
            else:
                if (
                    not tpl.campaign_id
                    or tpl.campaign_id not in cfg.campaigns
                    or not has_campaign_permission(fresh_user, tpl.campaign_id, req)
                ):
                    return web.json_response(
                        {"error": f"Missing '{req.value}' permission for this campaign"},
                        status=403,
                    )
            return None

        def _mutate(raw: dict[str, Any]) -> None:
            raw.setdefault("templates", {})[tid] = dumped_tpl
            for camp_id, camp_obj in raw.get("campaigns", {}).items():
                if not isinstance(camp_obj, dict):
                    continue
                lst = camp_obj.get("templates")
                if camp_id == tpl.campaign_id:
                    lst = camp_obj.setdefault("templates", [])
                    if tid not in lst:
                        lst.append(tid)
                elif isinstance(lst, list) and tid in lst and tpl.campaign_id is not None:
                    lst.remove(tid)

        return await save_and_reload(
            _mutate,
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_template,
        )

    async def handle_delete_template(request: web.Request) -> web.Response:
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        tid = request.match_info["template_id"]

        def _authorize_delete_template(fresh_user: User) -> web.Response | None:
            if fresh_user.is_admin():
                return None
            cfg = bridge.config
            cids = set(campaigns_for_template(cfg, tid))
            for rid, rcfg in cfg.routes.items():
                if rcfg.formatter == tid:
                    r_owners = set(campaigns_for_route(cfg, rid))
                    eff_r_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
                    if eff_r_cid:
                        r_owners.add(eff_r_cid)
                    if not r_owners:
                        return web.json_response(
                            {"error": "Template is referenced by a global route"}, status=403
                        )
                    cids.update(r_owners)
            if not cids or not all(
                has_campaign_permission(fresh_user, c, CampaignPermission.CARD_DELETE)
                for c in cids
            ):
                return web.json_response({"error": "Missing 'card.delete' permission"}, status=403)
            return None

        def _mutate(raw: dict[str, Any]) -> None:
            raw.setdefault("templates", {}).pop(tid, None)
            for camp in raw.get("campaigns", {}).values():
                if isinstance(camp, dict) and tid in camp.get("templates", []):
                    camp["templates"].remove(tid)

        return await save_and_reload(
            _mutate,
            request=request,
            min_role=Role.MEMBER,
            authorize=_authorize_delete_template,
        )

    async def handle_preview_template(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        body, err = await read_bounded_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            raw_tpl = body["template"]
            tpl = ReportTemplate.model_validate(
                {**raw_tpl, "template_id": raw_tpl.get("template_id", "preview")}
            )
            raw_events = body.get("events", [])
            if not isinstance(raw_events, list) or len(raw_events) > 50:
                return web.json_response(
                    {"error": "'events' must be a list of at most 50 events"}, status=400
                )
            events = [InternalEvent.model_validate(e) for e in raw_events]
        except Exception as exc:
            return web.json_response({"error": _sanitize_error_text(str(exc))}, status=400)
        dest_key = str(body.get("destination") or tpl.target_destination or "").strip()
        format_spec = None
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                _pipeline,
                _scheduler,
                _targets,
                _tpl_ids,
                fmt_resolver,
            ):
                res = await require(request, Role.MEMBER)
                if isinstance(res, web.Response):
                    return res
                if dest_key:
                    if res.is_admin() or dest_key not in cfg.destinations:
                        format_spec = (
                            fmt_resolver(dest_key)
                            if res.is_admin()
                            else bridge._destination_formats.get(dest_key)
                        )
                    elif can_access_destination(res, dest_key, cfg):
                        format_spec = fmt_resolver(dest_key)
                return web.json_response(preview_template(tpl, events, format_spec=format_spec))
        except TemplateBudgetExceededError as exc:
            return web.json_response({"error": _sanitize_error_text(str(exc))}, status=400)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    async def handle_enrich_event(request: web.Request) -> web.Response:
        """Run selected registered ContextProviders sequentially on a preview event."""
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        body, err = await read_bounded_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            current = InternalEvent.model_validate(body["event"])
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid event: {_sanitize_error_text(str(exc))}"}, status=400
            )
        enricher_ids = body.get("enrichers") or []
        if not isinstance(enricher_ids, list):
            return web.json_response({"error": "enrichers must be a list"}, status=400)
        deduped_enrichers = list(dict.fromkeys(str(pid) for pid in enricher_ids if str(pid)))
        if len(deduped_enrichers) > 16:
            return web.json_response(
                {"error": "At most 16 enrichers may be executed per request"}, status=400
            )

        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                targets_reg,
                _tpl_ids,
                _fmt_resolver,
            ):
                user = await require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                allowed_targets: set[str] | None = None
                if not user.is_admin():
                    req_cid = str(body.get("campaign_id") or "").strip() or None
                    if req_cid is not None:
                        eff_cid = req_cid if req_cid in cfg.campaigns else None
                    elif current.target_id:
                        matching_cids = [
                            cid
                            for cid, camp in cfg.campaigns.items()
                            if current.target_id in camp.targets
                            and cid in user.memberships
                        ]
                        eff_cid = matching_cids[0] if len(matching_cids) == 1 else None
                    else:
                        user_cids = [c for c in user.memberships if c in cfg.campaigns]
                        eff_cid = user_cids[0] if len(user_cids) == 1 else None
                    eff_camp = cfg.campaigns.get(eff_cid) if eff_cid else None
                    if not eff_cid or eff_camp is None:
                        return web.json_response({"error": "Forbidden"}, status=403)
                    scoped_cids = [eff_cid]
                    enrich_perms = (
                        CampaignPermission.DATA_POLL,
                        CampaignPermission.CARD_EDIT,
                        CampaignPermission.CARD_CREATE,
                    )
                    if not any(has_campaign_permission(user, eff_cid, p) for p in enrich_perms):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    if current.target_id and not can_access_target_with_permission(
                        user,
                        current.target_id,
                        cfg,
                        CampaignPermission.CAMPAIGN_VIEW,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    live_err = check_live_enrichers_allowed(
                        user, eff_cid, eff_camp, deduped_enrichers, pipeline._registry.providers
                    )
                    if live_err is not None:
                        return live_err
                    all_target_ids = set(cfg.targets.keys()) | {
                        t.target_id for t in targets_reg.list_all()
                    }
                    allowed_targets = {
                        tid
                        for tid in all_target_ids
                        if can_access_target_with_permission(
                            user,
                            tid,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        )
                    }

                results: dict[str, dict[str, Any]] = {}
                deadline = time.monotonic() + 25.0
                for name in deduped_enrichers:
                    provider = pipeline._registry.providers.get(name)
                    if provider is None:
                        results[name] = {"ok": False, "error": f"Unknown enricher '{name}'"}
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        results[name] = {"ok": False, "error": "Enrichment time budget exceeded"}
                        continue
                    orig_target_id = current.target_id
                    try:
                        candidate = current.model_copy(deep=True)
                        if allowed_targets is not None:
                            candidate.metadata["_strict_target_scope"] = True
                            candidate.metadata["_allowed_targets"] = set(allowed_targets)
                        step_timeout = min(10.0, remaining)
                        returned = await asyncio.wait_for(
                            provider.enrich(candidate), timeout=step_timeout
                        )
                        if not isinstance(returned, InternalEvent):
                            raise TypeError("Enricher returned invalid event")
                        if allowed_targets is not None:
                            returned.metadata.pop("_strict_target_scope", None)
                            returned.metadata.pop("_allowed_targets", None)
                            if (
                                returned.target_id != orig_target_id
                                and (
                                    not returned.target_id
                                    or returned.target_id not in allowed_targets
                                )
                            ):
                                raise ValueError(
                                    "Enricher changed target_id outside authorized scope"
                                )
                        current = returned
                        results[name] = {"ok": True}
                    except TimeoutError:
                        results[name] = {"ok": False, "error": f"Enricher '{name}' timed out"}
                    except Exception as exc:
                        results[name] = {"ok": False, "error": _sanitize_error_text(str(exc))}

                return web.json_response(
                    {"event": current.model_dump(mode="json"), "results": results}
                )
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    async def handle_simulate_route(request: web.Request) -> web.Response:
        """Run a step-by-step dry-run trace of a saved or draft route against events."""
        user = await require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        body, err = await read_bounded_json(request, max_bytes=max_simulate_body_bytes)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        raw_mode = str(body.get("trigger_mode") or "event_driven").strip()
        try:
            trigger_mode = TriggerMode(raw_mode)
        except ValueError:
            return web.json_response(
                {
                    "error": (
                        f"Invalid trigger_mode '{raw_mode}' "
                        "(expected event_driven, timed, or manual)"
                    )
                },
                status=400,
            )

        apply_filters, bool_err = parse_strict_bool(body, "apply_filters", True)
        if bool_err is not None:
            return bool_err
        run_enrichers, bool_err = parse_strict_bool(body, "run_enrichers", False)
        if bool_err is not None:
            return bool_err

        raw_expected_enrichers = body.get("expected_enrichers")
        expected_enrichers: list[str] | None = None
        if raw_expected_enrichers is not None:
            if not isinstance(raw_expected_enrichers, list) or not all(
                isinstance(x, str) for x in raw_expected_enrichers
            ):
                return web.json_response(
                    {"error": "'expected_enrichers' must be a list of strings"}, status=400
                )
            expected_enrichers = list(raw_expected_enrichers)

        raw_events = body.get("events")
        if not isinstance(raw_events, list) or not raw_events:
            return web.json_response(
                {"error": "'events' must be a non-empty list of event objects"},
                status=400,
            )
        if len(raw_events) > 50:
            return web.json_response(
                {"error": "At most 50 events may be simulated in a single request"},
                status=400,
            )
        try:
            events = [InternalEvent.model_validate(ev) for ev in raw_events]
        except Exception as exc:
            return web.json_response(
                {"error": f"Invalid event payload: {_sanitize_error_text(str(exc))}"},
                status=400,
            )

        raw_route = body.get("route")
        route_id = str(body.get("route_id") or "").strip()
        route_override: RouteEntryConfig | None = None

        if raw_route is not None:
            if not isinstance(raw_route, dict):
                return web.json_response({"error": "'route' must be a JSON object"}, status=400)
            cleaned = dict(raw_route)
            for ui_key in ("route_id", "paused", "timer_id", "_env"):
                cleaned.pop(ui_key, None)
            if cleaned.get("campaign_id") == "":
                cleaned["campaign_id"] = None
            if cleaned.get("update_key") == "":
                cleaned["update_key"] = None
            if cleaned.get("mode", "event_driven") != "timed":
                cleaned.pop("cron", None)
                cleaned.pop("interval_seconds", None)
            else:
                if cleaned.get("cron") == "":
                    cleaned["cron"] = None
                if cleaned.get("cron") and cleaned.get("interval_seconds") is not None:
                    cleaned.pop("interval_seconds", None)
            try:
                route_override = RouteEntryConfig.model_validate(cleaned)
            except Exception as exc:
                return web.json_response(
                    {"error": f"Invalid route config: {_sanitize_error_text(str(exc))}"},
                    status=400,
                )
            # Deduplicate enrichers & custom_filters
            dedup_enrichers = list(dict.fromkeys(route_override.enrichers))
            dedup_custom = list(dict.fromkeys(route_override.custom_filters))
            route_override = route_override.model_copy(
                update={"enrichers": dedup_enrichers, "custom_filters": dedup_custom}
            )
        elif not route_id:
            return web.json_response(
                {"error": "Either 'route_id' or 'route' must be provided"},
                status=400,
            )

        # Acquire a leased runtime generation AFTER body parsing so teardown cannot interrupt
        # simulation and authorization + execution share one pinned generation.
        try:
            async with bridge.acquire_runtime_generation() as (
                cfg,
                pipeline,
                _scheduler,
                targets_reg,
                template_ids,
                fmt_resolver,
            ):
                user = await require(request, Role.MEMBER)
                if isinstance(user, web.Response):
                    return user
                snapshot = (cfg, pipeline, targets_reg, template_ids, fmt_resolver)
                if route_override is not None:
                    route_cfg = route_override
                    effective_route_id = route_id or "draft_route"
                else:
                    saved = cfg.routes.get(route_id)
                    if saved is None:
                        if not user.is_admin():
                            return web.json_response({"error": "Forbidden"}, status=403)
                        return web.json_response(
                            {"error": f"Unknown route '{route_id}'"}, status=404
                        )
                    route_cfg = saved
                    effective_route_id = route_id

                # Resolve effective campaign ONCE against the leased generation
                eff_cid, eff_camp = pipeline._find_campaign(effective_route_id, route_cfg)
                allowed_targets_for_diag: set[str] | None = None

                # Authorize BEFORE collection-limit and consent-drift checks so inaccessible
                # routes return uniform 403 rather than leaking existence.
                if not user.is_admin():
                    if route_override is not None:
                        cid = route_cfg.campaign_id
                        if (
                            not cid
                            or cid not in cfg.campaigns
                            or not has_campaign_permission(
                                user, cid, CampaignPermission.ROUTE_MANAGE
                            )
                            or not has_campaign_permission(
                                user, cid, CampaignPermission.CAMPAIGN_VIEW
                            )
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        eff_cid = cid
                        eff_camp = cfg.campaigns[cid]
                        req_perm = CampaignPermission.ROUTE_MANAGE
                    else:
                        if (
                            not eff_cid
                            or eff_camp is None
                            or not has_campaign_permission(
                                user, eff_cid, CampaignPermission.CAMPAIGN_VIEW
                            )
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)
                        req_perm = CampaignPermission.CAMPAIGN_VIEW

                    scoped_cids = [eff_cid]
                    reg_formatters = set(pipeline._registry.formatters.keys())

                    if not can_access_formatter(
                        user,
                        route_cfg.formatter,
                        cfg,
                        template_ids,
                        registered_formatters=reg_formatters,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)

                    for tid in (*route_cfg.targets, *route_cfg.poll_targets):
                        if not can_access_target_with_permission(
                            user, tid, cfg, req_perm, campaign_ids=scoped_cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    for ev in events:
                        if ev.target_id and not can_access_target_with_permission(
                            user,
                            ev.target_id,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    for did in route_cfg.destinations:
                        if not can_access_destination_with_permission(
                            user, did, cfg, req_perm, campaign_ids=scoped_cids
                        ):
                            return web.json_response({"error": "Forbidden"}, status=403)

                    if not authorize_destination_groups(
                        user,
                        list(route_cfg.destination_groups),
                        cfg,
                        req_perm,
                        campaign_ids=scoped_cids,
                    ):
                        return web.json_response({"error": "Forbidden"}, status=403)

                    if run_enrichers and route_cfg.enrichers:
                        live_err = check_live_enrichers_allowed(
                            user,
                            eff_cid,
                            eff_camp,
                            list(route_cfg.enrichers),
                            pipeline._registry.providers,
                        )
                        if live_err is not None:
                            return live_err

                    all_target_ids = set(cfg.targets.keys()) | {
                        t.target_id for t in targets_reg.list_all()
                    }
                    allowed_targets_for_diag = {
                        tid
                        for tid in all_target_ids
                        if can_access_target_with_permission(
                            user,
                            tid,
                            cfg,
                            CampaignPermission.CAMPAIGN_VIEW,
                            campaign_ids=scoped_cids,
                        )
                    }

                # Reject stale saved-route enricher consent if server-side enrichers drifted
                if (
                    route_override is None
                    and run_enrichers
                    and expected_enrichers is not None
                    and list(route_cfg.enrichers) != expected_enrichers
                ):
                    return web.json_response(
                        {
                            "error": (
                                "Saved route enrichers changed since consent was granted; "
                                "refresh the route and re-confirm."
                            )
                        },
                        status=409,
                    )

                # Enforce collection bounds across all route lists
                if (
                    len(route_cfg.enrichers) > 16
                    or len(route_cfg.custom_filters) > 16
                    or len(route_cfg.targets) > 64
                    or len(route_cfg.poll_targets) > 64
                    or len(route_cfg.filters.event_types) > 64
                    or len(route_cfg.filters.has_traits) > 64
                    or len(route_cfg.filters.target_tags) > 64
                    or len(route_cfg.destinations) > 32
                    or len(route_cfg.destination_groups) > 16
                ):
                    return web.json_response(
                        {"error": "Route exceeds simulation collection limits"}, status=400
                    )

                result = await bridge.simulate_route(
                    effective_route_id,
                    events,
                    route_override=route_override,
                    trigger_mode=trigger_mode,
                    apply_filters=apply_filters,
                    allowed_targets=allowed_targets_for_diag,
                    effective_campaign=(eff_cid, eff_camp),
                    run_enrichers=run_enrichers,
                    snapshot=snapshot,
                )
                return web.json_response(result)
        except RuntimeError:
            return web.json_response(
                {"error": "Bridge runtime is unavailable after a failed reload"}, status=503
            )

    app.router.add_get("/api/v1/templates", handle_list_templates)
    app.router.add_put("/api/v1/templates/{template_id}", handle_put_template)
    app.router.add_delete("/api/v1/templates/{template_id}", handle_delete_template)
    app.router.add_post("/api/v1/templates/preview", handle_preview_template)
    app.router.add_post("/api/v1/events/enrich", handle_enrich_event)
    app.router.add_post("/api/v1/routes/simulate", handle_simulate_route)
