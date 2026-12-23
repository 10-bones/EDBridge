"""Optional AI Assistant & Orchestrator backed by the internal Skills Library.

Supports any local (Ollama, LM Studio, llama.cpp, vLLM) or account-based
(Google Gemini, OpenAI, Anthropic, OpenRouter) AI model configured under
``config.ai``. Operates in one of four explicit safety modes:

- ``disabled``             — AI disabled; no outbound model traffic.
- ``assistant``            — Read-only Q&A, diagnostics, and draft generation.
- ``orchestrator_confirm`` — Executes read-only inspection tools automatically and
  queues mutating actions as Pending Proposals requiring human approval.
- ``orchestrator_auto``    — Executes allowlisted orchestration actions immediately
  (still enforcing user RBAC and secret masking).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from edbridge.ai.providers import (
    PROVIDER_PRESETS,
    AiProviderAdapter,
    AiProviderError,
    ChatMessage,
    ModelResponse,
    ToolCall,
    ToolDefinition,
    resolve_ai_base_url,
    resolve_ai_network_policy,
    resolve_provider_adapter,
)
from edbridge.ai.skills import SkillRegistry
from edbridge.core.auth import (
    CampaignPermission,
    Role,
    User,
    allowed_destinations_for_user,
    allowed_targets_for_user,
    campaigns_for_route,
    campaigns_for_template,
    can_access_destination,
    can_access_target,
    has_campaign_permission,
    parse_role,
    visible_campaign_ids,
)
from edbridge.core.config import AiConfig, RouteEntryConfig
from edbridge.core.config_manager import mask_secrets
from edbridge.core.state import _run_cleanup_shielded
from edbridge.core.templates import ReportTemplate

if TYPE_CHECKING:
    from edbridge.core.app import BridgeApp

logger = logging.getLogger(__name__)

_ROLE_RANK: dict[Role, int] = {
    Role.MEMBER: 1,
    Role.COMMANDER: 1,
    Role.OPERATOR: 2,
    Role.ADMIN: 3,
}

MUTATING_ACTION_CATALOG: dict[str, dict[str, Any]] = {
    "trigger_route": {
        "label": "Trigger Route",
        "required_role": "operator",
        "description": "Run a configured route (live or dry-run preview).",
    },
    "pause_route": {
        "label": "Pause Route",
        "required_role": "operator",
        "description": "Pause a scheduled route timer.",
    },
    "resume_route": {
        "label": "Resume Route",
        "required_role": "operator",
        "description": "Resume a paused route timer.",
    },
    "retry_delivery": {
        "label": "Retry Failed Delivery",
        "required_role": "operator",
        "description": "Retry a pending or dead-letter outbox delivery.",
    },
    "reconcile_delivery": {
        "label": "Reconcile Uncertain Delivery",
        "required_role": "admin",
        "description": (
            "Resolve an uncertain delivery after checking the destination: resend it or "
            "mark it delivered. Always requires human approval."
        ),
    },
    "save_template": {
        "label": "Create / Update Report Template",
        "required_role": "admin",
        "description": "Validate and persist a report template to config.yaml.",
    },
    "save_route": {
        "label": "Create / Update Route",
        "required_role": "admin",
        "description": "Validate and persist a route definition to config.yaml.",
    },
}


def _has_role(actual_role: Role | str, required_role: Role | str) -> bool:
    actual = actual_role if isinstance(actual_role, Role) else parse_role(str(actual_role))
    required = (
        required_role if isinstance(required_role, Role) else parse_role(str(required_role))
    )
    return _ROLE_RANK.get(actual, 0) >= _ROLE_RANK.get(required, 99)


@dataclass
class ActionProposal:
    """A proposed orchestration action awaiting explicit user approval."""

    proposal_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str
    required_role: Literal["member", "operator", "admin"]
    created_by: str
    created_at: str
    expires_at: str
    status: Literal[
        "pending",
        "executing",
        "executed",
        "rejected",
        "failed",
        "expired",
        "cancelled",
        "uncertain",
    ] = "pending"
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "reason": self.reason,
            "required_role": self.required_role,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "result": self.result,
            "error": self.error,
        }


@dataclass
class OrchestratorTurnResult:
    """Result returned from an assistant/orchestrator chat interaction."""

    reply: str
    provider: str
    model: str
    mode: str
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    matched_skills: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "provider": self.provider,
            "model": self.model,
            "mode": self.mode,
            "tool_trace": self.tool_trace,
            "proposals": self.proposals,
            "matched_skills": self.matched_skills,
            "usage": self.usage,
        }


def _build_tool_definitions() -> list[ToolDefinition]:
    """Return the full catalog of read-only, skill, and orchestration tools."""
    return [
        ToolDefinition(
            name="list_skills",
            description=(
                "List available internal and authorized plugin/pack skills in the Skills Library."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="read_skill",
            description=(
                "Load the full Markdown instructions and examples for a specific skill_id "
                "from the Skills Library."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "skill_id": {
                        "type": "string",
                        "description": "Skill identifier from the Skill Index or list_skills.",
                    }
                },
                "required": ["skill_id"],
            },
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="get_system_status",
            description=(
                "Inspect live framework status: uptime, plugin count, active timers, "
                "delivery outbox counts, and loaded packs."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="list_packs_and_plugins",
            description=(
                "List installed Bridge Packs (with companions and artifacts) and "
                "registered server plugins with their trust status and capabilities."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="inspect_configuration",
            description=(
                "Read a secret-masked summary of configured routes, targets, destinations, "
                "destination groups, workspaces/campaigns, and templates."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "section": {
                        "type": "string",
                        "enum": [
                            "all",
                            "routes",
                            "targets",
                            "destinations",
                            "campaigns",
                            "templates",
                        ],
                        "description": "Which configuration section to inspect (default 'all').",
                    }
                },
                "required": [],
            },
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="list_run_history",
            description="Inspect recent route execution runs, statuses, durations, and errors.",
            parameters={
                "type": "object",
                "properties": {
                    "route_id": {
                        "type": "string",
                        "description": "Optional route_id filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum rows to return (1-50, default 15).",
                    },
                },
                "required": [],
            },
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="list_deliveries",
            description=(
                "Inspect outbound delivery outbox entries "
                "(pending, dead_letter, uncertain, or delivered)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["all", "pending", "dead_letter", "uncertain", "delivered"],
                        "description": "Optional status filter (default 'all').",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum deliveries to return (1-50, default 20).",
                    },
                },
                "required": [],
            },
            mutating=False,
            required_role="member",
        ),
        ToolDefinition(
            name="trigger_route",
            description=(
                "Trigger a configured route immediately. Set dry_run=true to preview output "
                "without sending to live destinations."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "route_id": {"type": "string", "description": "ID of the route to run."},
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true, formats output without sending live messages.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short explanation for why this route should be triggered.",
                    },
                },
                "required": ["route_id"],
            },
            mutating=True,
            required_role="operator",
        ),
        ToolDefinition(
            name="pause_route",
            description="Pause a scheduled route's active timer.",
            parameters={
                "type": "object",
                "properties": {
                    "route_id": {"type": "string", "description": "Route ID to pause."},
                    "reason": {"type": "string", "description": "Why this route should be paused."},
                },
                "required": ["route_id"],
            },
            mutating=True,
            required_role="operator",
        ),
        ToolDefinition(
            name="resume_route",
            description="Resume a paused route's scheduled timer.",
            parameters={
                "type": "object",
                "properties": {
                    "route_id": {"type": "string", "description": "Route ID to resume."},
                    "reason": {
                        "type": "string",
                        "description": "Why this route should be resumed.",
                    },
                },
                "required": ["route_id"],
            },
            mutating=True,
            required_role="operator",
        ),
        ToolDefinition(
            name="retry_delivery",
            description="Retry a pending or dead-letter outbound delivery immediately.",
            parameters={
                "type": "object",
                "properties": {
                    "delivery_id": {
                        "type": "string",
                        "description": "Delivery ID from list_deliveries.",
                    },
                    "reason": {"type": "string", "description": "Why this delivery is retried."},
                },
                "required": ["delivery_id"],
            },
            mutating=True,
            required_role="operator",
        ),
        ToolDefinition(
            name="reconcile_delivery",
            description=(
                "Resolve an 'uncertain' delivery (outcome unknown after a lost connection). "
                "Use action='resend' if the message is NOT in the destination, or "
                "'mark_delivered' if it already is (optionally supplying the verified "
                "external_message_id so future update_or_create deliveries PATCH that message). "
                "Always queued for human approval."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "delivery_id": {
                        "type": "string",
                        "description": "Delivery ID from list_deliveries (status 'uncertain').",
                    },
                    "action": {"type": "string", "enum": ["resend", "mark_delivered"]},
                    "external_message_id": {
                        "type": "string",
                        "description": (
                            "Optional verified external message ID (only valid with "
                            "action='mark_delivered') to bind future PATCH updates."
                        ),
                    },
                    "reason": {"type": "string", "description": "What was verified."},
                },
                "required": ["delivery_id", "action"],
            },
            mutating=True,
            required_role="admin",
        ),
        ToolDefinition(
            name="save_template",
            description=(
                "Create or update a mail-merge report template in config.yaml and reload."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "template_id": {
                        "type": "string",
                        "description": "Unique identifier for the template.",
                    },
                    "template": {
                        "type": "object",
                        "description": (
                            "ReportTemplate object with name, title, body, color, fields, etc."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": "Summary of what this template does.",
                    },
                },
                "required": ["template_id", "template"],
            },
            mutating=True,
            required_role="admin",
        ),
        ToolDefinition(
            name="save_route",
            description="Create or update a route definition in config.yaml and reload.",
            parameters={
                "type": "object",
                "properties": {
                    "route_id": {
                        "type": "string",
                        "description": "Unique identifier for the route.",
                    },
                    "route": {
                        "type": "object",
                        "description": (
                            "RouteEntryConfig object (mode, formatter, destinations, "
                            "targets/poll_targets, cron/interval_seconds, filters, etc.)."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": "Summary of what this route automates.",
                    },
                },
                "required": ["route_id", "route"],
            },
            mutating=True,
            required_role="admin",
        ),
    ]


class AiOrchestrator:
    """Manages an optional local/account AI model and its internal Skills Library."""

    def __init__(
        self,
        app: BridgeApp,
        *,
        provider_factory: Callable[[str], AiProviderAdapter] | None = None,
        builtin_skills_dir: Path | None = None,
        proposal_ttl_minutes: int = 30,
        max_proposals: int = 100,
    ) -> None:
        self._app = app
        self._provider_factory = provider_factory or resolve_provider_adapter
        self._proposal_ttl = timedelta(minutes=max(1, proposal_ttl_minutes))
        self._max_proposals = max(10, max_proposals)
        self._tools: dict[str, ToolDefinition] = {t.name: t for t in _build_tool_definitions()}
        self._proposals: OrderedDict[str, ActionProposal] = OrderedDict()
        self.skills = SkillRegistry(builtin_dir=builtin_skills_dir)

    @property
    def config(self) -> AiConfig:
        return self._app.config.ai

    @property
    def is_active(self) -> bool:
        return bool(self.config.enabled and self.config.mode != "disabled")

    def _effective_network_policy(self, cfg: AiConfig):
        return resolve_ai_network_policy(
            cfg,
            self._app.config.effective_network_policy(),
            auth_mode=self._app.config.interfaces.http.auth_mode,
        )

    def _prune_proposals(self) -> None:
        now = datetime.now(UTC)
        for prop in self._proposals.values():
            if prop.status == "pending":
                try:
                    exp = datetime.fromisoformat(prop.expires_at)
                    if now > exp:
                        prop.status = "expired"
                except ValueError:
                    pass
        while len(self._proposals) > self._max_proposals:
            self._proposals.popitem(last=False)

    def get_status(self) -> dict[str, Any]:
        """Return public, secret-free AI configuration, skills summary, and readiness metadata."""
        self._prune_proposals()
        cfg = self.config
        pending_count = sum(1 for p in self._proposals.values() if p.status == "pending")
        all_sk = self.skills.all_skills()
        builtin_count = sum(1 for s in all_sk if s.source_kind == "builtin")
        external_count = len(all_sk) - builtin_count
        return {
            "enabled": cfg.enabled,
            "active": self.is_active,
            "provider": cfg.provider,
            "model": cfg.model,
            "base_url": resolve_ai_base_url(cfg),
            "configured_base_url": cfg.base_url,
            "has_api_key": bool(cfg.api_key.strip()),
            "mode": cfg.mode,
            "allowed_actions": list(cfg.allowed_actions),
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens,
            "timeout_seconds": cfg.timeout_seconds,
            "max_tool_rounds": cfg.max_tool_rounds,
            "max_auto_skills": cfg.max_auto_skills,
            "skill_trust_mode": cfg.skill_trust_mode,
            "disabled_skills": list(cfg.disabled_skills),
            "allow_local_endpoint": cfg.allow_local_endpoint,
            "system_prompt": cfg.system_prompt,
            "pending_proposals": pending_count,
            "skills_count": len(all_sk),
            "builtin_skills_count": builtin_count,
            "external_skills_count": external_count,
            "rejected_skills_count": len(self.skills.rejected),
            "presets": list(PROVIDER_PRESETS.values()),
            "action_catalog": MUTATING_ACTION_CATALOG,
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "mutating": t.mutating,
                    "required_role": t.required_role,
                }
                for t in self._tools.values()
            ],
        }

    def list_skills(
        self,
        *,
        user_role: Role | str = Role.ADMIN,
        include_disabled: bool = False,
        include_rejected: bool = False,
    ) -> dict[str, Any]:
        """Return internal & authorized plugin/pack skills plus optional rejected audit entries."""
        skills = self.skills.list_skills(
            user_role=user_role,
            disabled_skills=self.config.disabled_skills,
            include_disabled=include_disabled,
        )
        out: dict[str, Any] = {
            "skill_trust_mode": self.config.skill_trust_mode,
            "skills": skills,
        }
        if include_rejected:
            out["rejected"] = [r.to_dict() for r in self.skills.rejected]
        return out

    def get_skill_detail(
        self,
        skill_id: str,
        *,
        user_role: Role | str = Role.ADMIN,
        allow_disabled: bool = False,
    ) -> dict[str, Any] | None:
        doc = self.skills.get_skill(
            skill_id,
            user_role=user_role,
            disabled_skills=self.config.disabled_skills,
            allow_disabled=allow_disabled,
        )
        if doc is None:
            return None
        return doc.to_detail(disabled=doc.skill_id in set(self.config.disabled_skills))

    def list_proposals(
        self, *, status: str | None = None, user: User | None = None
    ) -> list[dict[str, Any]]:
        self._prune_proposals()
        items = list(reversed(self._proposals.values()))
        if status and status != "all":
            items = [p for p in items if p.status == status]
        if user is not None and not user.is_admin():
            allowed_routes = self._allowed_route_ids(user)
            filtered: list[ActionProposal] = []
            for p in items:
                if p.created_by == user.username:
                    filtered.append(p)
                    continue
                rid = str(p.arguments.get("route_id") or "").strip()
                if rid and rid in allowed_routes:
                    filtered.append(p)
            items = filtered
        return [p.to_dict() for p in items]

    def _allowed_route_ids(self, user: User) -> set[str]:
        if user.is_admin():
            return set(self._app.config.routes.keys())
        vis = set(visible_campaign_ids(user, self._app.config))
        return {
            rid
            for rid in self._app.config.routes
            if set(campaigns_for_route(self._app.config, rid)) & vis
        }

    def _ensure_route_permission(
        self,
        user: User | None,
        route_id: str,
        permissions: tuple[CampaignPermission, ...],
    ) -> None:
        if user is None or user.is_admin():
            return
        cids = campaigns_for_route(self._app.config, route_id)
        for cid in cids:
            if any(has_campaign_permission(user, cid, perm) for perm in permissions):
                return
        raise PermissionError(
            f"Route '{route_id}' is outside your permitted workspaces"
        )

    def _ensure_route_trigger_access(
        self,
        user: User | None,
        route_id: str,
        *,
        dry_run: bool,
    ) -> None:
        """Enforce full campaign, target, and destination RBAC before triggering a route."""
        if user is None or user.is_admin():
            return
        req_perms = (
            (
                CampaignPermission.CAMPAIGN_VIEW,
                CampaignPermission.CARD_SEND,
                CampaignPermission.ROUTE_MANAGE,
            )
            if dry_run
            else (CampaignPermission.CARD_SEND,)
        )
        self._ensure_route_permission(user, route_id, req_perms)
        route_cfg = self._app.config.routes.get(route_id)
        if route_cfg is None:
            return
        for tid in (*route_cfg.targets, *route_cfg.poll_targets):
            if not can_access_target(user, tid, self._app.config):
                raise PermissionError(f"No access to data source '{tid}' for route '{route_id}'")
        if not dry_run:
            resolved = self._app.config.resolve_destinations(
                route_cfg.destinations, route_cfg.destination_groups
            )
            for did in resolved:
                if not can_access_destination(user, did, self._app.config):
                    raise PermissionError(
                        f"No access to destination '{did}' for route '{route_id}'"
                    )

    def get_proposal(self, proposal_id: str) -> ActionProposal | None:
        self._prune_proposals()
        return self._proposals.get(proposal_id)

    async def check_connection(self, override_config: AiConfig | None = None) -> dict[str, Any]:
        cfg = override_config or self.config
        adapter = self._provider_factory(cfg.provider)
        policy = self._effective_network_policy(cfg)
        return await adapter.health_check(cfg, policy)

    async def list_models(self, override_config: AiConfig | None = None) -> list[str]:
        cfg = override_config or self.config
        adapter = self._provider_factory(cfg.provider)
        policy = self._effective_network_policy(cfg)
        return await adapter.list_models(cfg, policy)

    def _available_tools_for(self, user_role: Role) -> list[ToolDefinition]:
        cfg = self.config
        out: list[ToolDefinition] = []
        allowed_set = set(cfg.allowed_actions)
        for tool in self._tools.values():
            if not _has_role(user_role, tool.required_role):
                continue
            if not tool.mutating or (
                cfg.mode in ("orchestrator_confirm", "orchestrator_auto")
                and tool.name in allowed_set
            ):
                out.append(tool)
        return out

    def _build_system_prompt(
        self,
        prompt: str,
        user_role: Role,
        username: str,
        *,
        user: User | None = None,
    ) -> tuple[str, list[str]]:
        ui_catalog = self._app.get_studio_ui_catalog()
        branding = ui_catalog.get("branding") or {}
        vocab = ui_catalog.get("vocabulary") or {}
        app_title = branding.get("app_title") or "Bridge Studio"
        group_word = vocab.get("groups") or "Workspaces"
        member_word = vocab.get("members") or "Members"

        overrides = self._app.packs.merged_overrides(
            enabled_plugin_ids=set(self._app.registry.plugins.keys()),
            admin_branding=self._app.config.app.branding,
            admin_vocabulary=self._app.config.app.vocabulary,
            skill_trust_mode=self.config.skill_trust_mode,
        )
        pack_contexts: list[str] = list(overrides.get("assistant_contexts") or [])

        mode = self.config.mode
        if mode == "assistant":
            mode_note = (
                "You are operating in READ-ONLY ASSISTANT mode. You may inspect live state "
                "using read-only tools and draft YAML/JSON configurations, but you cannot "
                "mutate configuration or trigger live actions."
            )
        elif mode == "orchestrator_confirm":
            mode_note = (
                "You are operating in ORCHESTRATOR (CONFIRM) mode. Read-only inspection tools "
                "execute immediately. When you invoke a mutating tool (trigger/pause/resume "
                "route, retry delivery, save template/route), it creates a Pending Proposal "
                "that the user can approve with one click."
            )
        else:
            mode_note = (
                "You are operating in ORCHESTRATOR (AUTO) mode. Allowlisted orchestration "
                "actions execute immediately subject to the caller's RBAC permissions. Be "
                "concise, verify state before mutating, and summarize every action taken."
            )

        if user is not None and not user.is_admin():
            route_count = len(self._allowed_route_ids(user))
            target_count = len(allowed_targets_for_user(user, self._app.config))
            dest_count = len(allowed_destinations_for_user(user, self._app.config))
            camp_count = len(visible_campaign_ids(user, self._app.config))
        else:
            route_count = len(self._app.config.routes)
            target_count = len(self._app.config.targets)
            dest_count = len(self._app.config.destinations)
            camp_count = len(self._app.config.campaigns)

        lines = [
            f"You are the attached AI Assistant and Orchestrator for {app_title}.",
            mode_note,
            (
                f"Active caller: '{username}' (role: {user_role.value}). "
                f"Domain terms: groups='{group_word}', members='{member_word}'."
            ),
            (
                "Current snapshot: "
                f"{len(self._app.registry.plugins)} plugins "
                f"({', '.join(sorted(self._app.registry.plugins.keys())) or 'none'}), "
                f"{len(self._app.packs.packs)} packs "
                f"({', '.join(sorted(self._app.packs.packs.keys())) or 'none'}), "
                f"{route_count} routes, "
                f"{target_count} targets, "
                f"{dest_count} destinations, "
                f"{camp_count} {group_word.lower()}."
            ),
            (
                "Security rule: never ask the user to paste raw secrets or API keys into chat; "
                "refer to secrets using ${ENV_VAR} placeholders."
            ),
        ]

        # Compact Skill Index + progressive attachment of matched skills
        skill_index = self.skills.render_skill_index(
            user_role=user_role,
            disabled_skills=self.config.disabled_skills,
        )
        if skill_index:
            lines.append(
                "Skills Library (call `read_skill(skill_id)` whenever a skill applies):\n"
                + skill_index
            )

        matched_docs = self.skills.match_skills(
            prompt,
            user_role=user_role,
            disabled_skills=self.config.disabled_skills,
            max_results=self.config.max_auto_skills,
        )
        matched_ids = [d.skill_id for d in matched_docs]
        for doc in matched_docs:
            lines.append(f"### Active Skill: {doc.skill_id} ({doc.name})\n{doc.instructions}")

        if pack_contexts:
            lines.append("Loaded Bridge Pack domain context:\n" + "\n".join(pack_contexts))
        if self.config.system_prompt.strip():
            lines.append("Administrator instructions:\n" + self.config.system_prompt.strip())
        return "\n\n".join(lines), matched_ids

    async def chat(
        self,
        prompt: str,
        *,
        history: list[dict[str, Any]] | None = None,
        user_role: Role | str = Role.ADMIN,
        username: str = "operator",
        user: User | None = None,
    ) -> OrchestratorTurnResult:
        """Run a multi-step tool-calling assistant/orchestrator turn."""
        if not self.is_active:
            raise AiProviderError(
                "AI Assistant & Orchestrator is currently disabled. Enable it under "
                "Configuration -> AI Model (or set ai.enabled: true in config.yaml)."
            )

        if user is not None:
            role = user.role
            username = user.username
        else:
            role = user_role if isinstance(user_role, Role) else parse_role(str(user_role))
        cfg = self.config
        adapter = self._provider_factory(cfg.provider)
        policy = self._effective_network_policy(cfg)
        tools = self._available_tools_for(role)
        sys_prompt, matched_skills = self._build_system_prompt(
            prompt, role, username, user=user
        )

        messages: list[ChatMessage] = [ChatMessage(role="system", content=sys_prompt)]
        for turn in (history or [])[-20:]:
            r = str(turn.get("role", "")).strip()
            c = str(turn.get("content", "")).strip()
            if r in ("user", "assistant") and c:
                messages.append(ChatMessage(role=r, content=c))
        messages.append(ChatMessage(role="user", content=prompt.strip()))

        tool_trace: list[dict[str, Any]] = []
        created_proposals: list[dict[str, Any]] = []
        total_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
        last_resp: ModelResponse | None = None

        max_rounds = max(0, int(cfg.max_tool_rounds))
        for _round in range(max_rounds + 1):
            resp = await adapter.chat(messages, tools, cfg, policy)
            last_resp = resp
            total_usage["prompt_tokens"] += int(resp.usage.get("prompt_tokens") or 0)
            total_usage["completion_tokens"] += int(resp.usage.get("completion_tokens") or 0)

            if not resp.tool_calls or _round >= max_rounds:
                return OrchestratorTurnResult(
                    reply=resp.content or "(Model returned an empty response.)",
                    provider=resp.provider or cfg.provider,
                    model=resp.model or cfg.model,
                    mode=cfg.mode,
                    tool_trace=tool_trace,
                    proposals=created_proposals,
                    matched_skills=matched_skills,
                    usage=total_usage,
                )

            messages.append(
                ChatMessage(
                    role="assistant",
                    content=resp.content,
                    tool_calls=list(resp.tool_calls),
                )
            )
            for tc in resp.tool_calls:
                outcome, proposal_dict = await self._handle_tool_call(
                    tc, user_role=role, username=username, user=user
                )
                tool_trace.append(
                    {
                        "tool": tc.name,
                        "arguments": tc.arguments,
                        "status": outcome.get("status", "ok"),
                        "summary": outcome.get("summary", ""),
                    }
                )
                if proposal_dict is not None:
                    created_proposals.append(proposal_dict)
                messages.append(
                    ChatMessage(
                        role="tool",
                        name=tc.name,
                        tool_call_id=tc.id,
                        content=json.dumps(outcome, default=str),
                    )
                )

        assert last_resp is not None
        return OrchestratorTurnResult(
            reply=last_resp.content or "(Completed orchestration tool rounds.)",
            provider=last_resp.provider or cfg.provider,
            model=last_resp.model or cfg.model,
            mode=cfg.mode,
            tool_trace=tool_trace,
            proposals=created_proposals,
            matched_skills=matched_skills,
            usage=total_usage,
        )

    async def _handle_tool_call(
        self,
        tc: ToolCall,
        *,
        user_role: Role,
        username: str,
        user: User | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        tool = self._tools.get(tc.name)
        if tool is None:
            return {"status": "error", "error": f"Unknown tool '{tc.name}'"}, None
        if not _has_role(user_role, tool.required_role):
            return {
                "status": "denied",
                "error": (
                    f"Tool '{tc.name}' requires role '{tool.required_role}' "
                    f"(caller has '{user_role.value}')"
                ),
            }, None

        if not tool.mutating:
            try:
                data = await self._execute_tool(
                    tc.name, tc.arguments, username=username, user_role=user_role, user=user
                )
                return {"status": "ok", "data": data, "summary": f"Read {tc.name}"}, None
            except PermissionError as exc:
                return {"status": "denied", "error": str(exc), "summary": str(exc)}, None
            except Exception as exc:
                return {"status": "error", "error": str(exc), "summary": str(exc)}, None

        # Mutating orchestration action
        cfg = self.config
        if cfg.mode == "assistant":
            return {
                "status": "denied",
                "error": "Mutating tools are disabled in read-only assistant mode.",
            }, None
        if tc.name not in set(cfg.allowed_actions):
            return {
                "status": "denied",
                "error": f"Action '{tc.name}' is not in ai.allowed_actions.",
            }, None

        if cfg.mode == "orchestrator_confirm" or tc.name == "reconcile_delivery":
            # Verify campaign/target/destination scope before queuing a proposal
            try:
                if tc.name == "trigger_route":
                    rid = str(tc.arguments.get("route_id") or "").strip()
                    if rid:
                        dry_run = bool(tc.arguments.get("dry_run", True))
                        self._ensure_route_trigger_access(user, rid, dry_run=dry_run)
                elif tc.name in ("pause_route", "resume_route"):
                    rid = str(tc.arguments.get("route_id") or "").strip()
                    if rid:
                        self._ensure_route_permission(
                            user, rid, (CampaignPermission.ROUTE_MANAGE,)
                        )
            except PermissionError as exc:
                return {"status": "denied", "error": str(exc), "summary": str(exc)}, None

            proposal = self._create_proposal(tool, tc.arguments, username=username)
            prop_dict = proposal.to_dict()
            return (
                {
                    "status": "proposed",
                    "proposal_id": proposal.proposal_id,
                    "requires_approval": True,
                    "summary": f"Proposed {tc.name} (awaiting approval)",
                    "message": (
                        f"Queued proposal '{proposal.proposal_id}' for '{tc.name}'. "
                        "Explain what it will do so the user can approve or reject it."
                    ),
                },
                prop_dict,
            )

        # orchestrator_auto mode
        try:
            result = await self._execute_tool(
                tc.name, tc.arguments, username=username, user_role=user_role, user=user
            )
            return {
                "status": "executed",
                "data": result,
                "summary": f"Executed {tc.name}",
            }, None
        except PermissionError as exc:
            return {"status": "denied", "error": str(exc), "summary": str(exc)}, None
        except Exception as exc:
            return {"status": "error", "error": str(exc), "summary": str(exc)}, None

    def _create_proposal(
        self, tool: ToolDefinition, arguments: dict[str, Any], *, username: str
    ) -> ActionProposal:
        self._prune_proposals()
        now = datetime.now(UTC)
        clean_args = {k: v for k, v in arguments.items() if k != "reason"}
        reason = str(arguments.get("reason") or f"Requested '{tool.name}' via AI Orchestrator")
        proposal = ActionProposal(
            proposal_id=f"prop_{uuid.uuid4().hex[:12]}",
            tool_name=tool.name,
            arguments=clean_args,
            reason=reason,
            required_role=tool.required_role,
            created_by=username,
            created_at=now.isoformat(),
            expires_at=(now + self._proposal_ttl).isoformat(),
        )
        self._proposals[proposal.proposal_id] = proposal
        return proposal

    async def approve_proposal(
        self,
        proposal_id: str,
        *,
        approver_role: Role | str,
        approver_name: str,
        approver: User | None = None,
    ) -> ActionProposal:
        self._prune_proposals()
        if not self.is_active or self.config.mode not in (
            "orchestrator_confirm",
            "orchestrator_auto",
        ):
            raise PermissionError(
                "Cannot approve orchestration proposals while AI Orchestrator is disabled "
                "or in read-only assistant mode"
            )
        prop = self._proposals.get(proposal_id)
        if prop is None:
            raise KeyError(f"Unknown proposal '{proposal_id}'")
        if prop.status != "pending":
            raise ValueError(f"Proposal '{proposal_id}' is already {prop.status}")
        effective_role = approver.role if approver is not None else approver_role
        effective_name = approver.username if approver is not None else approver_name
        if not _has_role(effective_role, prop.required_role):
            raise PermissionError(
                f"Approving '{prop.tool_name}' requires role '{prop.required_role}'"
            )
        if prop.tool_name not in set(self.config.allowed_actions):
            raise PermissionError(f"Action '{prop.tool_name}' is not in ai.allowed_actions")

        role_obj = (
            effective_role
            if isinstance(effective_role, Role)
            else parse_role(str(effective_role))
        )
        # Transition synchronously before awaiting to prevent concurrent double-execution TOCTOU
        prop.status = "executing"
        try:
            result = await self._execute_tool(
                prop.tool_name,
                prop.arguments,
                username=f"ai:{effective_name}",
                user_role=role_obj,
                user=approver,
            )
            prop.status = "executed"
            prop.result = result
            prop.error = None
        except PermissionError:
            prop.status = "pending"
            raise
        except asyncio.CancelledError:
            prop.status = "uncertain"
            prop.error = "Execution cancelled while in progress; verify target state before retry"
            raise
        except Exception as exc:
            prop.status = "failed"
            prop.error = str(exc)
        return prop

    def reject_proposal(
        self, proposal_id: str, *, user: User | None = None
    ) -> ActionProposal:
        self._prune_proposals()
        prop = self._proposals.get(proposal_id)
        if prop is None:
            raise KeyError(f"Unknown proposal '{proposal_id}'")
        if prop.status != "pending":
            raise ValueError(f"Proposal '{proposal_id}' is already {prop.status}")
        if user is not None and not user.is_admin():
            rid = str(prop.arguments.get("route_id") or "").strip()
            if prop.created_by != user.username and (
                not rid or rid not in self._allowed_route_ids(user)
            ):
                raise PermissionError(f"Cannot reject proposal '{proposal_id}' outside your scope")
        prop.status = "rejected"
        return prop

    async def _execute_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        username: str,
        user_role: Role = Role.ADMIN,
        user: User | None = None,
    ) -> dict[str, Any]:
        app = self._app

        if name == "list_skills":
            return self.list_skills(user_role=user_role, include_disabled=False)

        if name == "read_skill":
            sid = str(args.get("skill_id") or "").strip()
            if not sid:
                raise ValueError("'skill_id' is required")
            detail = self.get_skill_detail(sid, user_role=user_role, allow_disabled=False)
            if detail is None:
                raise KeyError(f"Skill '{sid}' not found or not available for your role")
            return detail

        if name == "get_system_status":
            return app.get_status()

        if name == "list_packs_and_plugins":
            return {
                "packs": app.packs.serialize_catalog(),
                "plugins": [
                    {
                        "plugin_id": p.get("plugin_id"),
                        "name": p.get("name"),
                        "version": p.get("version"),
                        "trust": p.get("trust"),
                        "alignment_ok": (p.get("alignment") or {}).get("ok", True),
                    }
                    for p in app.list_plugins()
                ],
            }

        if name == "inspect_configuration":
            section = str(args.get("section") or "all")
            full = mask_secrets(app.config.model_dump(mode="json"))
            keys = [
                "routes",
                "targets",
                "destinations",
                "destination_groups",
                "campaigns",
                "templates",
            ]
            if section != "all" and section not in keys:
                raise ValueError(f"Unknown configuration section '{section}'")
            scoped = {k: dict(full.get(k) or {}) for k in keys}
            if user is not None and not user.is_admin():
                vis_cids = set(visible_campaign_ids(user, app.config))
                allowed_tids = allowed_targets_for_user(user, app.config)
                allowed_dids = allowed_destinations_for_user(user, app.config)
                allowed_rids = self._allowed_route_ids(user)
                allowed_tpls = {
                    tid
                    for tid in app.config.templates
                    if set(campaigns_for_template(app.config, tid)) & vis_cids
                }
                scoped["campaigns"] = {
                    k: v for k, v in scoped["campaigns"].items() if k in vis_cids
                }
                scoped["targets"] = {
                    k: v for k, v in scoped["targets"].items() if k in allowed_tids
                }
                scoped["destinations"] = {
                    k: v for k, v in scoped["destinations"].items() if k in allowed_dids
                }
                scoped["destination_groups"] = {
                    k: v
                    for k, v in scoped["destination_groups"].items()
                    if isinstance(v, dict)
                    and set(v.get("destinations") or []).issubset(allowed_dids)
                }
                scoped["routes"] = {
                    k: v for k, v in scoped["routes"].items() if k in allowed_rids
                }
                scoped["templates"] = {
                    k: v for k, v in scoped["templates"].items() if k in allowed_tpls
                }
            if section == "all":
                return scoped
            return {section: scoped[section]}

        if name == "list_run_history":
            limit = max(1, min(50, int(args.get("limit") or 15)))
            route_id = str(args.get("route_id") or "").strip() or None
            if user is not None and not user.is_admin():
                allowed_rids = self._allowed_route_ids(user)
                if route_id is not None and route_id not in allowed_rids:
                    raise PermissionError(
                        f"Route '{route_id}' is outside your permitted workspaces"
                    )
                rows = await app.get_run_history(limit=max(limit * 4, 100), route_id=route_id)
                rows = [r for r in rows if r.get("route_id") in allowed_rids][:limit]
            else:
                rows = await app.get_run_history(limit=limit, route_id=route_id)
            return {"count": len(rows), "runs": rows}

        if name == "list_deliveries":
            limit = max(1, min(50, int(args.get("limit") or 20)))
            status = str(args.get("status") or "all").strip()
            statuses = None if status == "all" else [status]
            if user is not None and not user.is_admin():
                allowed_rids = self._allowed_route_ids(user)
                allowed_dids = allowed_destinations_for_user(user, app.config)
                rows = await app.list_delivery_outbox(
                    statuses=statuses, limit=max(limit * 4, 100)
                )
                rows = [
                    r
                    for r in rows
                    if r.get("route_id") in allowed_rids
                    and str(r.get("destination_id") or "") in allowed_dids
                ][:limit]
            else:
                rows = await app.list_delivery_outbox(statuses=statuses, limit=limit)
            return {"count": len(rows), "deliveries": rows}

        if name == "trigger_route":
            route_id = str(args.get("route_id") or "").strip()
            if not route_id:
                raise ValueError("'route_id' is required")
            dry_run = bool(args.get("dry_run", True))
            self._ensure_route_trigger_access(user, route_id, dry_run=dry_run)
            res = await app.trigger_route(
                route_id, dry_run=dry_run, triggered_by=f"ai:{username}"
            )
            return {
                "route_id": route_id,
                "dry_run": dry_run,
                "status": res.status,
                "events_in": res.events_in,
                "messages_out": res.messages_out,
                "duration_ms": res.duration_ms,
                "error": res.error,
                "receipts": [r.model_dump(mode="json") for r in res.receipts],
            }

        if name == "pause_route":
            route_id = str(args.get("route_id") or "").strip()
            if not route_id:
                raise ValueError("'route_id' is required")
            self._ensure_route_permission(user, route_id, (CampaignPermission.ROUTE_MANAGE,))
            ok = app.pause_route(route_id)
            return {"route_id": route_id, "paused": ok}

        if name == "resume_route":
            route_id = str(args.get("route_id") or "").strip()
            if not route_id:
                raise ValueError("'route_id' is required")
            self._ensure_route_permission(user, route_id, (CampaignPermission.ROUTE_MANAGE,))
            ok = app.resume_route(route_id)
            return {"route_id": route_id, "resumed": ok}

        if name == "retry_delivery":
            delivery_id = str(args.get("delivery_id") or "").strip()
            if not delivery_id:
                raise ValueError("'delivery_id' is required")
            if user is not None and not user.is_admin():
                item = await app.state.get_delivery_outbox_item(delivery_id)
                if item is None:
                    raise KeyError(f"Unknown delivery '{delivery_id}'")
                dest_id = str(item.get("destination_id") or "")
                if not can_access_destination(user, dest_id, app.config):
                    raise PermissionError(
                        f"No access to destination '{dest_id}' for delivery '{delivery_id}'"
                    )
                self._ensure_route_permission(
                    user,
                    str(item.get("route_id") or ""),
                    (CampaignPermission.ROUTE_MANAGE, CampaignPermission.CARD_SEND),
                )
            return await app.retry_delivery_now(delivery_id)

        if name == "reconcile_delivery":
            delivery_id = str(args.get("delivery_id") or "").strip()
            action = str(args.get("action") or "").strip()
            if not delivery_id or action not in ("resend", "mark_delivered"):
                raise ValueError("'delivery_id' and action 'resend'|'mark_delivered' are required")
            raw_ext_id = args.get("external_message_id")
            if raw_ext_id is not None and not isinstance(raw_ext_id, str):
                raise ValueError("'external_message_id' must be a string")
            clean_ext_id = raw_ext_id.strip() if isinstance(raw_ext_id, str) else ""
            if user is not None and not user.is_admin():
                raise PermissionError("Reconciling deliveries requires the admin role")
            return await app.reconcile_delivery(
                delivery_id,
                action,
                external_message_id=clean_ext_id or None,
            )

        if name == "save_template":
            template_id = str(args.get("template_id") or "").strip()
            raw_tpl = args.get("template")
            if not template_id or not isinstance(raw_tpl, dict):
                raise ValueError("'template_id' and object 'template' are required")
            if app.config_manager is None:
                raise RuntimeError("Config persistence is unavailable (no config_path configured)")
            tpl_payload = {**raw_tpl, "template_id": template_id}
            validated = ReportTemplate.model_validate(tpl_payload)
            async with app.config_lock:
                snap = app.config_manager.snapshot()
                prev_cfg = app.config
                raw_cfg = app.config_manager.read_raw()
                raw_cfg.setdefault("templates", {})[template_id] = validated.model_dump(
                    mode="json", exclude={"template_id"}
                )
                new_cfg = app.config_manager.save_raw(raw_cfg)
                try:
                    await app.reload(new_cfg)
                except BaseException:
                    app.config_manager.restore(snap)
                    with contextlib.suppress(BaseException):
                        await _run_cleanup_shielded(app.reload(prev_cfg))
                    raise
            return {"ok": True, "template_id": template_id}

        if name == "save_route":
            route_id = str(args.get("route_id") or "").strip()
            raw_route = args.get("route")
            if not route_id or not isinstance(raw_route, dict):
                raise ValueError("'route_id' and object 'route' are required")
            if app.config_manager is None:
                raise RuntimeError("Config persistence is unavailable (no config_path configured)")
            validated = RouteEntryConfig.model_validate(raw_route)
            async with app.config_lock:
                snap = app.config_manager.snapshot()
                prev_cfg = app.config
                raw_cfg = app.config_manager.read_raw()
                raw_cfg.setdefault("routes", {})[route_id] = validated.model_dump(
                    mode="json", exclude_none=True
                )
                new_cfg = app.config_manager.save_raw(raw_cfg)
                try:
                    await app.reload(new_cfg)
                except BaseException:
                    app.config_manager.restore(snap)
                    with contextlib.suppress(BaseException):
                        await _run_cleanup_shielded(app.reload(prev_cfg))
                    raise
            return {"ok": True, "route_id": route_id}

        raise ValueError(f"Unhandled tool '{name}'")
