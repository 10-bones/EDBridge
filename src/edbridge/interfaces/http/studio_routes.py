"""Studio & Admin REST routes (auth, setup, schemas, config CRUD, templates, preview)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
from typing import Any

from aiohttp import web

from edbridge.core.app import BridgeApp
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    allowed_destinations_for_user,
    allowed_targets_for_user,
    campaigns_for_template,
    can_access_destination_with_permission,
    can_access_target_with_permission,
    has_campaign_permission,
    role_at_least,
    visible_campaign_ids,
)
from edbridge.core.pipeline import _sanitize_error_text
from edbridge.core.state import _run_cleanup_shielded
from edbridge.interfaces.http.ai_routes import register_ai_routes
from edbridge.interfaces.http.auth import check_control_auth
from edbridge.interfaces.http.auth_routes import register_auth_routes
from edbridge.interfaces.http.campaigns_routes import register_campaigns_routes
from edbridge.interfaces.http.config_routes import register_config_routes
from edbridge.interfaces.http.deliveries_routes import register_deliveries_routes
from edbridge.interfaces.http.discord_app_routes import register_discord_app_routes
from edbridge.interfaces.http.metrics_routes import register_metrics_routes
from edbridge.interfaces.http.packs_routes import register_packs_routes
from edbridge.interfaces.http.security_routes import register_security_routes
from edbridge.interfaces.http.stream_routes import register_stream_routes
from edbridge.interfaces.http.templates_routes import register_templates_routes

SESSION_COOKIE = "edbridge_session"
logger = logging.getLogger(__name__)


def _is_trusted_proxy_ip(remote_ip: str, trusted_proxies: list[str]) -> bool:
    clean = (remote_ip or "").strip()
    if not clean or not trusted_proxies:
        return False
    try:
        addr = ipaddress.ip_address(clean.strip("[]"))
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
    except ValueError:
        return False
    for entry in trusted_proxies:
        raw_entry = entry.strip()
        if not raw_entry:
            continue
        try:
            net = ipaddress.ip_network(raw_entry, strict=False)
            if addr.version == net.version and addr in net:
                return True
        except ValueError:
            continue
    return False


def _parse_proxy_groups(raw: str) -> set[str]:
    if not raw:
        return set()
    # Authelia uses comma-separated groups; Authentik/Caddy may use comma, semicolon, or pipe
    normalized = raw.replace(";", ",").replace("|", ",")
    return {part.strip().lower() for part in normalized.split(",") if part.strip()}


def resolve_client_ip(request: web.Request, trusted_proxies: list[str]) -> str:
    """Resolve the real client IP for audit/Fail2ban, honoring X-Forwarded-For only from proxies."""
    remote = (request.remote or "").strip()
    if not remote or not _is_trusted_proxy_ip(remote, trusted_proxies):
        return remote

    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        # Walk right-to-left skipping trusted proxy hops so spoofed leftmost values are ignored
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        for hop in reversed(parts):
            clean_hop = hop.strip("[]")
            try:
                ipaddress.ip_address(clean_hop)
            except ValueError:
                continue
            if not _is_trusted_proxy_ip(clean_hop, trusted_proxies):
                return clean_hop

    x_real = request.headers.get("X-Real-IP", "").strip().strip("[]")
    if x_real:
        try:
            ipaddress.ip_address(x_real)
            return x_real
        except ValueError:
            pass
    return remote


async def resolve_request_user_with_source(
    request: web.Request, bridge: BridgeApp, api_token: str
) -> tuple[User | None, str | None]:
    """Resolve authenticated user and auth source ('session'|'api_token'|'proxy'|'local')."""
    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie:
        user = await bridge.auth.resolve_session(cookie)
        if user is not None:
            return user, "session"

    if api_token and check_control_auth(request, api_token):
        return User(user_id="api-token", username="api", role=Role.ADMIN), "api_token"

    http_cfg = bridge.config.interfaces.http
    if (
        http_cfg.trusted_proxy_auth_enabled
        and http_cfg.trusted_proxies
        and _is_trusted_proxy_ip((request.remote or "").strip(), http_cfg.trusted_proxies)
    ):
        client_ip = resolve_client_ip(request, http_cfg.trusted_proxies)
        raw_user = request.headers.get(http_cfg.trusted_proxy_user_header, "").strip()
        if not raw_user or len(raw_user) > 128 or any(ord(c) < 32 for c in raw_user):
            bridge.audit.record(
                "auth.proxy_sso_denied",
                outcome="failure",
                remote_ip=client_ip,
                detail={"reason": "missing_or_invalid_user_header"},
            )
            # Fail closed: never fall through to local-admin when arriving via SSO proxy
            return None, None

        db_user, is_disabled = await bridge.auth.lookup_user_for_sso(raw_user)
        if is_disabled:
            bridge.audit.record(
                "auth.proxy_sso_denied",
                outcome="failure",
                actor=raw_user,
                remote_ip=client_ip,
                detail={"reason": "user_disabled"},
            )
            return None, None

        groups = _parse_proxy_groups(
            request.headers.get(http_cfg.trusted_proxy_groups_header, "")
        )
        admin_grps = {g.lower() for g in http_cfg.trusted_proxy_admin_groups}
        oper_grps = {g.lower() for g in http_cfg.trusted_proxy_operator_groups}

        mapped_role: Role | None = None
        if admin_grps and (groups & admin_grps):
            mapped_role = Role.ADMIN
        elif oper_grps and (groups & oper_grps):
            mapped_role = Role.OPERATOR
        elif db_user is not None:
            mapped_role = db_user.role
        elif http_cfg.trusted_proxy_default_role != "none":
            mapped_role = Role(http_cfg.trusted_proxy_default_role)

        if mapped_role is not None:
            if db_user is not None:
                return db_user.model_copy(update={"role": mapped_role}), "proxy"
            return (
                User(
                    user_id=f"proxy:{raw_user}",
                    username=raw_user,
                    role=mapped_role,
                ),
                "proxy",
            )
        bridge.audit.record(
            "auth.proxy_sso_denied",
            outcome="failure",
            actor=raw_user,
            remote_ip=client_ip,
            detail={"reason": "no_matching_group_or_user"},
        )
        # Fail closed: never fall through to local-admin when SSO identity is rejected
        return None, None

    auth_mode = http_cfg.auth_mode
    if auth_mode == "local" and not api_token:
        return User(user_id="local-admin", username="local", role=Role.ADMIN), "local"

    return None, None


async def resolve_request_user(
    request: web.Request, bridge: BridgeApp, api_token: str
) -> User | None:
    """Resolve authenticated user via session cookie, Bearer token, trusted proxy SSO, or local."""
    user, _src = await resolve_request_user_with_source(request, bridge, api_token)
    return user


def register_studio_routes(app: web.Application, bridge: BridgeApp, api_token: str) -> None:
    """Register auth, setup wizard, schema catalog, template, and config CRUD routes."""
    _config_lock = bridge.config_lock
    _setup_lock = asyncio.Lock()
    _LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
    _PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Real-IP", "Forwarded")

    def _is_loopback_remote(remote_ip: str) -> bool:
        clean = (remote_ip or "").strip()
        if not clean:
            return False
        if clean in _LOOPBACK:
            return True

        try:
            addr = ipaddress.ip_address(clean.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            return addr.is_loopback
        except ValueError:
            return False

    def _is_trusted_proxy(remote_ip: str) -> bool:
        clean = (remote_ip or "").strip()
        if not clean:
            return False

        try:
            addr = ipaddress.ip_address(clean.strip("[]"))
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
        except ValueError:
            return False
        for entry in bridge.config.interfaces.http.trusted_proxies:
            raw_entry = entry.strip()
            if not raw_entry:
                continue
            try:
                net = ipaddress.ip_network(raw_entry, strict=False)
                if addr.version == net.version and addr in net:
                    return True
            except ValueError:
                continue
        return False

    def _is_secure_request(request: web.Request) -> bool:
        if request.secure:
            return True
        if _is_trusted_proxy((request.remote or "").strip()):
            return request.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
        return False

    def _effective_token() -> str:
        return bridge.config.interfaces.http.api_token or api_token

    _MAX_SIMULATE_BODY_BYTES = 1_048_576
    _MAX_PERSIST_BODY_BYTES = 524_288
    _MAX_TRIGGER_BODY_BYTES = 65_536

    def _has_env_interpolation_str(val: str) -> bool:
        """Strictly O(N) linear check for `${...}` environment-variable interpolation syntax."""
        idx = val.find("${")
        return idx != -1 and val.find("}", idx + 2) != -1

    def _contains_env_interpolation(obj: Any, _depth: int = 0) -> bool:
        if _depth > 64:
            return True
        if isinstance(obj, str):
            return _has_env_interpolation_str(obj)
        if isinstance(obj, (list, tuple)):
            return any(_contains_env_interpolation(item, _depth + 1) for item in obj)
        if isinstance(obj, dict):
            return any(
                _contains_env_interpolation(k, _depth + 1)
                or _contains_env_interpolation(v, _depth + 1)
                for k, v in obj.items()
            )
        return False

    async def _wait_ready_or_503() -> web.Response | None:
        try:
            await bridge.wait_runtime_ready()
        except RuntimeError:
            return web.json_response({"error": "Service temporarily unavailable"}, status=503)
        return None

    def _parse_strict_bool(
        body: dict[str, Any], key: str, default: bool
    ) -> tuple[bool, web.Response | None]:
        if key not in body:
            return default, None
        val = body[key]
        if not isinstance(val, bool):
            return False, web.json_response(
                {"error": f"'{key}' must be a JSON boolean"}, status=400
            )
        return val, None

    async def _read_bounded_json(
        request: web.Request,
        *,
        max_bytes: int = _MAX_SIMULATE_BODY_BYTES,
        allow_empty: bool = False,
    ) -> tuple[dict[str, Any] | None, web.Response | None]:
        if request.content_length is not None and request.content_length > max_bytes:
            return None, web.json_response(
                {"error": f"Request payload exceeds {max_bytes} byte limit"}, status=413
            )
        buf = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None, web.json_response(
                    {"error": f"Request payload exceeds {max_bytes} byte limit"}, status=413
                )
        if allow_empty and not buf.strip():
            return {}, None
        try:
            body = json.loads(buf.decode("utf-8"))
        except Exception:
            return None, web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return None, web.json_response({"error": "JSON object body required"}, status=400)
        return body, None

    async def _read_json(request: web.Request) -> tuple[dict[str, Any] | None, web.Response | None]:
        return await _read_bounded_json(request, max_bytes=_MAX_SIMULATE_BODY_BYTES)

    async def _require(request: web.Request, role: Role = Role.OPERATOR) -> User | web.Response:
        user = await resolve_request_user(request, bridge, _effective_token())
        if user is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not role_at_least(user.role, role):
            return web.json_response({"error": "Forbidden"}, status=403)
        return user

    async def _save_and_reload(
        mutate: Any,
        *,
        request: web.Request,
        min_role: Role,
        env_updates: dict[str, str] | None = None,
        include_config: bool | None = None,
        authorize: Any | None = None,
        after_reload: Any | None = None,
    ) -> web.Response:
        if bridge.config_manager is None:
            return web.json_response(
                {"error": "Config persistence is unavailable (no config_path)"}, status=501
            )
        async with _config_lock:
            fresh_user = await resolve_request_user(request, bridge, _effective_token())
            if fresh_user is None:
                return web.json_response({"error": "Unauthorized"}, status=401)
            if not role_at_least(fresh_user.role, min_role):
                return web.json_response({"error": "Forbidden"}, status=403)
            if authorize is not None:
                denied = authorize(fresh_user)
                if isinstance(denied, web.Response):
                    return denied
            if not fresh_user.is_admin() and env_updates:
                return web.json_response(
                    {"error": "Only admins may update environment variables"}, status=403
                )
            snap = bridge.config_manager.snapshot()
            prev_cfg = bridge.config
            raw = bridge.config_manager.read_raw()
            saved = False
            bridge._reload_skipped_teardown = False
            try:
                mutate(raw)
                new_cfg = bridge.config_manager.save_raw(raw, env_updates=env_updates)
                saved = True
                bridge._keep_closed_on_reload_error = True
                try:
                    await bridge.reload(new_cfg)
                finally:
                    bridge._keep_closed_on_reload_error = False
            except BaseException as exc:
                rollback_ok = not saved
                try:
                    bridge.config_manager.restore(snap)
                    if saved:
                        if bridge._reload_skipped_teardown:
                            rollback_ok = not bridge._runtime_degraded
                        else:
                            await _run_cleanup_shielded(bridge.reload(prev_cfg))
                            rollback_ok = True
                except BaseException:
                    logger.exception("Rollback failed after config reload error")
                    rollback_ok = False
                finally:
                    if not rollback_ok:
                        bridge._runtime_degraded = True
                        bridge._runtime_ready.set()
                if isinstance(exc, Exception):
                    return web.json_response(
                        {"error": _sanitize_error_text(str(exc))}, status=400
                    )
                raise
            cleanup_warning: str | None = None
            if after_reload is not None:
                try:
                    await after_reload()
                except Exception as exc:
                    logger.exception("Post-reload cleanup hook failed")
                    cleanup_warning = _sanitize_error_text(str(exc)) or type(exc).__name__
            show_cfg = (
                fresh_user.is_admin()
                if include_config is None
                else include_config
            )
            payload: dict[str, Any] = {"ok": True}
            if cleanup_warning is not None:
                payload["warning"] = f"Post-reload buffer cleanup failed: {cleanup_warning}"
            if show_cfg:
                payload["config"] = bridge.config_manager.read_masked()
            return web.json_response(payload)

    # --- Auth & Setup ---


    def _session_stream_key(cookie: str) -> str:
        raw = (cookie or "").strip()
        if not raw:
            return ""
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


    # --- Schemas, Samples & Entities ---

    def _can_access_group_in_campaign(
        user: User,
        gid: str,
        cid: str,
        cfg: Any,
        permission: CampaignPermission,
    ) -> bool:
        """Return True iff ``user`` has ``permission`` on ``cid``, ``cid`` owns ``gid``,
        and every destination in ``gid`` is authorized within that SAME campaign ``cid``."""
        if user.is_admin():
            return gid in cfg.destination_groups
        camp = cfg.campaigns.get(cid)
        grp = cfg.destination_groups.get(gid)
        if camp is None or grp is None:
            return False
        if gid not in camp.destination_groups:
            return False
        if not has_campaign_permission(user, cid, permission):
            return False
        return all(
            can_access_destination_with_permission(
                user, did, cfg, permission, campaign_ids=[cid]
            )
            for did in grp.destinations
        )

    def _project_campaign_for_user(
        user: User, camp_dict: dict[str, Any], cfg: Any
    ) -> dict[str, Any]:
        """Return an explicit projection of a campaign stripped of inaccessible bindings."""
        if user.is_admin():
            return camp_dict
        cid = str(camp_dict.get("campaign_id") or "")
        vis_targets = [
            tid
            for tid in (camp_dict.get("targets") or [])
            if can_access_target_with_permission(
                user, tid, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
            )
        ]
        vis_dests = [
            did
            for did in (camp_dict.get("destinations") or [])
            if can_access_destination_with_permission(
                user, did, cfg, CampaignPermission.CAMPAIGN_VIEW, campaign_ids=[cid]
            )
        ]
        vis_groups = [
            gid
            for gid in (camp_dict.get("destination_groups") or [])
            if _can_access_group_in_campaign(user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW)
        ]
        vis_routes: list[str] = []
        for rid in camp_dict.get("routes") or []:
            rcfg = cfg.routes.get(rid)
            if rcfg is None:
                continue
            eff_cid, _ = bridge.pipeline._find_campaign(rid, rcfg)
            if eff_cid == cid:
                vis_routes.append(rid)
        vis_templates = [
            tid
            for tid in (camp_dict.get("templates") or [])
            if tid in cfg.templates and cid in campaigns_for_template(cfg, tid)
        ]
        return {
            "campaign_id": cid,
            "name": camp_dict.get("name", ""),
            "description": camp_dict.get("description", ""),
            "domain": camp_dict.get("domain", ""),
            "color": camp_dict.get("color", ""),
            "enabled": bool(camp_dict.get("enabled", True)),
            "tags": list(camp_dict.get("tags") or []),
            "variables": dict(camp_dict.get("variables") or {}),
            "targets": vis_targets,
            "destinations": vis_dests,
            "destination_groups": vis_groups,
            "routes": vis_routes,
            "templates": vis_templates,
            "enrichers": list(camp_dict.get("enrichers") or []),
        }

    def _filter_catalog_for_user(
        user: User, cat: dict[str, Any], *, cfg: Any | None = None
    ) -> dict[str, Any]:
        if user.is_admin():
            return cat
        active_cfg = cfg if cfg is not None else bridge.config
        vis_c = set(visible_campaign_ids(user, active_cfg))
        cat["campaigns"] = [
            _project_campaign_for_user(user, c, active_cfg)
            for c in cat.get("campaigns", [])
            if c["campaign_id"] in vis_c
        ]
        cat["templates"] = {
            tid: tpl
            for tid, tpl in cat.get("templates", {}).items()
            if set(campaigns_for_template(active_cfg, tid)).intersection(vis_c)
        }
        all_tpl_ids = set(bridge.templates.keys()) | set(active_cfg.templates.keys())
        visible_tpl_ids = set(cat["templates"].keys())
        if isinstance(cat.get("formatters"), list):
            cat["formatters"] = [
                f for f in cat["formatters"] if f not in all_tpl_ids or f in visible_tpl_ids
            ]
        allowed_d = allowed_destinations_for_user(user, active_cfg)
        if isinstance(cat.get("destination_instance_formats"), dict):
            cat["destination_instance_formats"] = {
                did: spec
                for did, spec in cat["destination_instance_formats"].items()
                if did in allowed_d
            }
        cat["destination_groups"] = {
            gid: grp
            for gid, grp in cat.get("destination_groups", {}).items()
            if any(
                _can_access_group_in_campaign(
                    user, gid, cid, active_cfg, CampaignPermission.CAMPAIGN_VIEW
                )
                for cid in vis_c
            )
        }
        return cat

    async def handle_schemas(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        return web.json_response(
            _filter_catalog_for_user(user, bridge.get_schema_catalog(), cfg=cfg)
        )

    async def handle_resources(request: web.Request) -> web.Response:
        """Safe non-secret list of sources, destinations, bundles, and campaigns for the user."""
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, pipeline, _scheduler, targets_reg, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        schemas = pipeline._registry.config_schemas().get("destinations", {})
        allowed_t = allowed_targets_for_user(user, cfg)
        allowed_d = allowed_destinations_for_user(user, cfg)
        vis_c = set(visible_campaign_ids(user, cfg))
        if user.is_admin():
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
        else:
            targets = [
                {
                    "target_id": tid,
                    "plugin": t.plugin,
                    "enabled": t.enabled,
                    "tags": list(t.tags),
                    "auto": False,
                    "label": tid,
                }
                for tid, t in cfg.targets.items()
                if tid in allowed_t
            ]
        destinations = [
            {
                "destination_id": did,
                "plugin": d.plugin,
                "enabled": d.enabled,
                "category": d.category or schemas.get(d.plugin, {}).get("x-category", "messaging"),
            }
            for did, d in cfg.destinations.items()
            if did in allowed_d
        ]
        groups = {
            gid: g.model_dump(mode="json")
            for gid, g in cfg.destination_groups.items()
            if user.is_admin()
            or any(
                _can_access_group_in_campaign(
                    user, gid, cid, cfg, CampaignPermission.CAMPAIGN_VIEW
                )
                for cid in vis_c
            )
        }
        campaigns = [
            _project_campaign_for_user(
                user, {"campaign_id": cid, **camp.model_dump(mode="json")}, cfg
            )
            for cid, camp in cfg.campaigns.items()
            if user.is_admin() or cid in vis_c
        ]
        return web.json_response(
            {
                "targets": targets,
                "destinations": destinations,
                "destination_groups": groups,
                "campaigns": campaigns,
            }
        )

    async def handle_sources_overview(request: web.Request) -> web.Response:
        user = await _require(request, Role.MEMBER)
        if isinstance(user, web.Response):
            return user
        unready = await _wait_ready_or_503()
        if unready is not None:
            return unready
        cfg, _pipeline, _scheduler, _targets, _tpl_ids, _fmt_resolver = (
            bridge.get_runtime_snapshot()
        )
        allowed_t = None if user.is_admin() else allowed_targets_for_user(user, cfg)
        overview = bridge.get_sources_overview(allowed_targets=allowed_t)
        return web.json_response(overview)


    def _can_access_formatter(
        user: User,
        formatter_name: str,
        cfg: Any,
        template_ids: set[str],
        *,
        registered_formatters: set[str] | None = None,
        campaign_ids: list[str] | None = None,
    ) -> bool:
        if user.is_admin():
            return True
        if formatter_name not in template_ids:
            if registered_formatters is not None:
                return formatter_name in registered_formatters
            return True
        tpl_cids = set(campaigns_for_template(cfg, formatter_name))
        if not tpl_cids:
            return False
        if campaign_ids is not None:
            return any(
                c in tpl_cids
                and has_campaign_permission(user, c, CampaignPermission.CAMPAIGN_VIEW)
                for c in campaign_ids
            )
        return any(
            has_campaign_permission(user, c, CampaignPermission.CAMPAIGN_VIEW) for c in tpl_cids
        )

    def _authorize_destination_groups(
        user: User,
        group_ids: list[str],
        cfg: Any,
        permission: CampaignPermission,
        *,
        campaign_ids: list[str] | None = None,
    ) -> bool:
        if user.is_admin():
            return True
        check_cids = campaign_ids if campaign_ids is not None else list(user.memberships.keys())
        for gid in group_ids:
            if not any(
                _can_access_group_in_campaign(user, gid, c, cfg, permission)
                for c in check_cids
            ):
                return False
        return True

    def _check_live_enrichers_allowed(
        user: User,
        eff_cid: str | None,
        eff_camp: Any,
        enricher_names: list[str],
        providers: dict[str, Any],
    ) -> web.Response | None:
        if user.is_admin() or not enricher_names:
            return None
        live_names = [
            ename
            for ename in enricher_names
            if getattr(providers.get(ename), "preview_safe", False) is not True
        ]
        if not live_names:
            return None
        if not eff_cid or eff_camp is None:
            return web.json_response({"error": "Forbidden"}, status=403)
        enrich_perms = (
            CampaignPermission.DATA_POLL,
            CampaignPermission.CARD_EDIT,
            CampaignPermission.CARD_CREATE,
        )
        if not any(has_campaign_permission(user, eff_cid, perm) for perm in enrich_perms):
            return web.json_response(
                {
                    "error": (
                        "Running live enrichers requires data.poll, card.edit, "
                        "or card.create permission on this campaign"
                    )
                },
                status=403,
            )
        # Fail closed: non-admins may only run live enrichers explicitly allowlisted on the campaign
        allowed_enrichers = set(eff_camp.enrichers or [])
        if not allowed_enrichers or any(ename not in allowed_enrichers for ename in live_names):
            return web.json_response({"error": "Forbidden"}, status=403)
        return None

    _ALLOWED_EDITOR_ASSET_EXTS = frozenset(
        {
            ".html",
            ".htm",
            ".js",
            ".mjs",
            ".css",
            ".svg",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".woff",
            ".woff2",
            ".json",
        }
    )
    _MAX_EDITOR_ASSET_BYTES = 2 * 1024 * 1024  # 2 MiB

    async def _resolve_current_user(request: web.Request) -> User | None:
        return await resolve_request_user(request, bridge, _effective_token())

    app.router.add_get("/api/v1/schemas", handle_schemas)
    app.router.add_get("/api/v1/resources", handle_resources)
    app.router.add_get("/api/v1/sources/overview", handle_sources_overview)

    register_auth_routes(
        app,
        bridge,
        session_cookie=SESSION_COOKIE,
        setup_lock=_setup_lock,
        config_lock=_config_lock,
        proxy_headers=_PROXY_HEADERS,
        resolve_user=_resolve_current_user,
        require=_require,
        read_json=_read_json,
        save_and_reload=_save_and_reload,
        is_secure_request=_is_secure_request,
        is_loopback_remote=_is_loopback_remote,
        session_stream_key=_session_stream_key,
        effective_token=_effective_token,
    )
    register_stream_routes(
        app,
        bridge,
        session_cookie=SESSION_COOKIE,
        resolve_user=_resolve_current_user,
        require=_require,
        session_stream_key=_session_stream_key,
    )
    register_campaigns_routes(
        app,
        bridge,
        config_lock=_config_lock,
        max_persist_body_bytes=_MAX_PERSIST_BODY_BYTES,
        max_trigger_body_bytes=_MAX_TRIGGER_BODY_BYTES,
        resolve_user=_resolve_current_user,
        require=_require,
        read_bounded_json=_read_bounded_json,
        save_and_reload=_save_and_reload,
        wait_ready_or_503=_wait_ready_or_503,
        parse_strict_bool=_parse_strict_bool,
        contains_env_interpolation=_contains_env_interpolation,
        project_campaign_for_user=_project_campaign_for_user,
        can_access_group_in_campaign=_can_access_group_in_campaign,
        can_access_formatter=_can_access_formatter,
        authorize_destination_groups=_authorize_destination_groups,
    )
    register_templates_routes(
        app,
        bridge,
        config_lock=_config_lock,
        max_persist_body_bytes=_MAX_PERSIST_BODY_BYTES,
        max_simulate_body_bytes=_MAX_SIMULATE_BODY_BYTES,
        resolve_user=_resolve_current_user,
        require=_require,
        read_bounded_json=_read_bounded_json,
        save_and_reload=_save_and_reload,
        wait_ready_or_503=_wait_ready_or_503,
        parse_strict_bool=_parse_strict_bool,
        contains_env_interpolation=_contains_env_interpolation,
        can_access_formatter=_can_access_formatter,
        authorize_destination_groups=_authorize_destination_groups,
        check_live_enrichers_allowed=_check_live_enrichers_allowed,
    )
    register_config_routes(
        app,
        bridge,
        config_lock=_config_lock,
        max_persist_body_bytes=_MAX_PERSIST_BODY_BYTES,
        max_simulate_body_bytes=_MAX_SIMULATE_BODY_BYTES,
        allowed_asset_exts=_ALLOWED_EDITOR_ASSET_EXTS,
        max_asset_bytes=_MAX_EDITOR_ASSET_BYTES,
        resolve_user=_resolve_current_user,
        require=_require,
        read_json=_read_json,
        read_bounded_json=_read_bounded_json,
        save_and_reload=_save_and_reload,
        contains_env_interpolation=_contains_env_interpolation,
        can_access_formatter=_can_access_formatter,
        authorize_destination_groups=_authorize_destination_groups,
    )
    register_security_routes(
        app,
        bridge,
        config_lock=_config_lock,
        require=_require,
        read_json=_read_json,
        save_and_reload=_save_and_reload,
    )
    register_metrics_routes(
        app,
        bridge,
        resolve_user=_resolve_current_user,
    )
    register_packs_routes(
        app,
        bridge,
        config_lock=_config_lock,
        allowed_asset_exts=_ALLOWED_EDITOR_ASSET_EXTS,
        max_asset_bytes=_MAX_EDITOR_ASSET_BYTES,
        resolve_user=_resolve_current_user,
        require=_require,
        read_json=_read_json,
    )
    register_deliveries_routes(
        app,
        bridge,
        resolve_user=_resolve_current_user,
        require=_require,
        read_json=_read_json,
    )
    register_ai_routes(
        app,
        bridge,
        require=_require,
        read_json=_read_json,
        save_and_reload=_save_and_reload,
    )
    register_discord_app_routes(
        app,
        bridge,
        require=_require,
        read_json=_read_json,
        save_and_reload=_save_and_reload,
    )
