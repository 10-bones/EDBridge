"""AI Orchestrator, proposals, and skills REST routes."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge.ai.providers import AiProviderError
from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role, User
from edbridge.core.config import AiConfig, expand_env_tree
from edbridge.core.config_manager import MASK_SENTINEL

RequireRoleFn = Callable[[web.Request, Role], Awaitable[User | web.Response]]
ReadJsonFn = Callable[[web.Request], Awaitable[tuple[dict[str, Any] | None, web.Response | None]]]
SaveAndReloadFn = Callable[..., Awaitable[web.Response]]

_AI_CONFIG_FIELDS = (
    "enabled",
    "provider",
    "model",
    "base_url",
    "api_key",
    "mode",
    "allowed_actions",
    "system_prompt",
    "temperature",
    "max_tokens",
    "timeout_seconds",
    "max_tool_rounds",
    "max_auto_skills",
    "skill_trust_mode",
    "disabled_skills",
    "allow_local_endpoint",
    "extra_headers",
)


def register_ai_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    require: RequireRoleFn,
    read_json: ReadJsonFn,
    save_and_reload: SaveAndReloadFn,
) -> None:
    """Register AI assistant, config, proposal approval, and skill management routes."""

    def _resolve_draft_ai_config(body: dict[str, Any] | None) -> AiConfig:
        base = bridge.config.ai.model_dump(mode="json")
        if not body:
            return bridge.config.ai
        merged = {**base}
        for field_name in _AI_CONFIG_FIELDS:
            if field_name in body:
                val = body[field_name]
                if field_name == "api_key" and val == MASK_SENTINEL:
                    continue
                merged[field_name] = val
        expanded = expand_env_tree(merged)
        return AiConfig.model_validate(expanded)

    async def handle_ai_status(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        status = bridge.ai.get_status()
        if not res.is_admin():
            status = dict(status)
            status.pop("system_prompt", None)
            status.pop("configured_base_url", None)
            status.pop("base_url", None)
        return web.json_response(status)

    async def handle_put_ai_config(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)

        env_updates_raw = body.get("env_updates")
        env_updates: dict[str, str] | None = None
        if isinstance(env_updates_raw, dict):
            env_updates = {
                str(k): str(v) for k, v in env_updates_raw.items() if str(k).strip()
            }

        def _mutate(raw: dict[str, Any]) -> None:
            existing_ai = raw.get("ai") if isinstance(raw.get("ai"), dict) else {}
            merged = dict(existing_ai)
            for field_name in _AI_CONFIG_FIELDS:
                if field_name in body:
                    val = body[field_name]
                    if field_name == "api_key" and val == MASK_SENTINEL:
                        continue
                    merged[field_name] = val
            # Validate with expanded env (merged with any incoming env_updates)
            test_env = dict(os.environ)
            if env_updates:
                test_env.update(env_updates)
            AiConfig.model_validate(expand_env_tree(merged, env=test_env))
            raw["ai"] = merged

        resp = await save_and_reload(
            _mutate,
            request=request,
            min_role=Role.ADMIN,
            env_updates=env_updates,
            include_config=False,
        )
        if resp.status == 200:
            return web.json_response({"ok": True, "ai": bridge.ai.get_status()})
        return resp

    async def handle_ai_check(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        try:
            draft = _resolve_draft_ai_config(body)
            result = await bridge.ai.check_connection(draft)
            return web.json_response(result)
        except (AiProviderError, Exception) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ai_models(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}
        try:
            draft = _resolve_draft_ai_config(body)
            models = await bridge.ai.list_models(draft)
            return web.json_response(
                {"ok": True, "provider": draft.provider, "models": models}
            )
        except (AiProviderError, Exception) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_ai_chat(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        body, err = await read_json(request)
        if err is not None or body is None:
            return err or web.json_response({"error": "Invalid JSON body"}, status=400)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return web.json_response({"error": "'prompt' is required"}, status=400)
        history = body.get("history")
        if history is not None and not isinstance(history, list):
            return web.json_response({"error": "'history' must be a list"}, status=400)
        try:
            turn = await bridge.ai.chat(
                prompt,
                history=history,
                user_role=user.role,
                username=user.username,
                user=user,
            )
            return web.json_response({"ok": True, **turn.to_dict()})
        except AiProviderError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def handle_ai_list_proposals(request: web.Request) -> web.Response:
        res = await require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        status_filter = request.query.get("status")
        return web.json_response(
            {"proposals": bridge.ai.list_proposals(status=status_filter, user=user)}
        )

    async def handle_ai_approve_proposal(request: web.Request) -> web.Response:
        res = await require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        proposal_id = request.match_info["proposal_id"]
        try:
            prop = await bridge.ai.approve_proposal(
                proposal_id,
                approver_role=user.role,
                approver_name=user.username,
                approver=user,
            )
            return web.json_response({"ok": prop.status == "executed", "proposal": prop.to_dict()})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_ai_reject_proposal(request: web.Request) -> web.Response:
        res = await require(request, Role.OPERATOR)
        if isinstance(res, web.Response):
            return res
        user = res
        proposal_id = request.match_info["proposal_id"]
        try:
            prop = bridge.ai.reject_proposal(proposal_id, user=user)
            return web.json_response({"ok": True, "proposal": prop.to_dict()})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def handle_ai_list_skills(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        is_admin = user.is_admin()
        data = bridge.ai.list_skills(
            user_role=user.role,
            include_disabled=is_admin,
            include_rejected=is_admin,
        )
        return web.json_response(data)

    async def handle_ai_get_skill(request: web.Request) -> web.Response:
        res = await require(request, Role.MEMBER)
        if isinstance(res, web.Response):
            return res
        user = res
        skill_id = request.match_info["skill_id"]
        detail = bridge.ai.get_skill_detail(
            skill_id, user_role=user.role, allow_disabled=user.is_admin()
        )
        if detail is None:
            return web.json_response({"error": f"Skill '{skill_id}' not found"}, status=404)
        return web.json_response({"skill": detail})

    async def handle_ai_toggle_skill(request: web.Request) -> web.Response:
        res = await require(request, Role.ADMIN)
        if isinstance(res, web.Response):
            return res
        skill_id = request.match_info["skill_id"]
        if bridge.ai.skills.get_skill(skill_id, allow_disabled=True) is None:
            return web.json_response({"error": f"Unknown skill '{skill_id}'"}, status=404)
        body, err = await read_json(request)
        if err is not None or body is None or "enabled" not in body:
            return err or web.json_response({"error": "'enabled' boolean is required"}, status=400)
        want_enabled = bool(body["enabled"])

        def _mutate(raw: dict[str, Any]) -> None:
            ai_sec = raw.setdefault("ai", {})
            disabled = list(ai_sec.get("disabled_skills") or [])
            if want_enabled:
                disabled = [s for s in disabled if s != skill_id]
            elif skill_id not in disabled:
                disabled.append(skill_id)
            ai_sec["disabled_skills"] = disabled

        resp = await save_and_reload(
            _mutate, request=request, min_role=Role.ADMIN, include_config=False
        )
        if resp.status == 200:
            return web.json_response(
                {"ok": True, "skill_id": skill_id, "enabled": want_enabled}
            )
        return resp

    app.router.add_get("/api/v1/ai/status", handle_ai_status)
    app.router.add_put("/api/v1/ai/config", handle_put_ai_config)
    app.router.add_post("/api/v1/ai/check", handle_ai_check)
    app.router.add_post("/api/v1/ai/models", handle_ai_models)
    app.router.add_post("/api/v1/ai/chat", handle_ai_chat)
    app.router.add_get("/api/v1/ai/proposals", handle_ai_list_proposals)
    app.router.add_post("/api/v1/ai/proposals/{proposal_id}/approve", handle_ai_approve_proposal)
    app.router.add_get("/api/v1/ai/skills", handle_ai_list_skills)
    app.router.add_get("/api/v1/ai/skills/{skill_id:.+}", handle_ai_get_skill)
    app.router.add_put("/api/v1/ai/skills/{skill_id:.+}", handle_ai_toggle_skill)
    app.router.add_post("/api/v1/ai/proposals/{proposal_id}/reject", handle_ai_reject_proposal)
