"""Tests for the optional local/account AI Assistant & Orchestrator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from edbridge.ai.orchestrator import AiOrchestrator
from edbridge.ai.providers import (
    AiProviderAdapter,
    AiProviderError,
    AnthropicAdapter,
    ChatMessage,
    GeminiAdapter,
    ModelResponse,
    OllamaAdapter,
    OpenAICompatibleAdapter,
    ToolCall,
    ToolDefinition,
)
from edbridge.ai.skills import SkillRegistry
from edbridge.core.app import BridgeApp
from edbridge.core.auth import Role
from edbridge.core.config import (
    AiConfig,
    AppSettings,
    BridgeConfig,
    DestinationEntryConfig,
    OutboundNetworkPolicy,
    RouteEntryConfig,
)
from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.interfaces import (
    BridgePlugin,
    EventSink,
    MessageFormatter,
    TargetPoller,
)
from edbridge.core.manifest import (
    DestinationFormatSpec,
    PluginManifest,
    PluginProvides,
    PluginSkillSpec,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target
from edbridge.interfaces.http.server import create_web_app


class _DummyPoller(TargetPoller):
    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        return [
            InternalEvent(
                event_type="demo.ping",
                source_id="demo_ai",
                target_id=target.target_id,
                data={"ok": True},
            )
        ]


class _DummyFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        return [OutboundMessage(title="Demo Ping", body="Everything nominal")]


class _DummySink(EventSink):
    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        self.sent.append(message)
        return DeliveryReceipt(destination_id=destination_id, status="sent")


class _DemoPlugin(BridgePlugin):
    plugin_id = "demo_ai"
    version = "1.0.0"
    default_permissions = (Permission.EVENT_PUBLISH,)
    manifest = PluginManifest(
        plugin_id="demo_ai",
        name="Demo AI Plugin",
        version="1.0.0",
        required_permissions=[Permission.EVENT_PUBLISH],
        provides=PluginProvides(
            pollers=["demo_ai.feed"],
            formatters=["demo_ai.fmt"],
            sinks=["demo_ai.sink"],
        ),
        destination_formats={
            "demo_ai.sink": DestinationFormatSpec(display_name="Demo Sink", markup="plain")
        },
    )

    def __init__(self) -> None:
        self.sink = _DummySink()

    async def initialize(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_poller("demo_ai.feed", _DummyPoller())
        registry.register_formatter("demo_ai.fmt", _DummyFormatter())
        registry.register_sink("demo_ai.sink", self.sink)


class _ScriptedAdapter(AiProviderAdapter):
    """Deterministic in-memory provider adapter for testing multi-turn tool orchestration."""

    provider_id = "scripted"

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)
        self.recorded_messages: list[list[ChatMessage]] = []
        self.recorded_tools: list[list[str]] = []

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        self.recorded_messages.append(list(messages))
        self.recorded_tools.append([t.name for t in tools])
        if not self._responses:
            return ModelResponse(content="Done.", model=config.model, provider=config.provider)
        return self._responses.pop(0)


def _make_config(
    *,
    ai: AiConfig | None = None,
    db_path: str = ":memory:",
) -> BridgeConfig:
    return BridgeConfig(
        app=AppSettings(database_path=db_path),
        ai=ai or AiConfig(),
        destinations={
            "demo_dest": DestinationEntryConfig(
                plugin="demo_ai.sink",
                settings={"webhook_url": "https://secret.example/hook/super-secret-token"},
            )
        },
        routes={
            "demo_route": RouteEntryConfig(
                mode="manual",
                formatter="demo_ai.fmt",
                destinations=["demo_dest"],
            )
        },
    )


@pytest.mark.asyncio
async def test_disabled_by_default_and_assistant_masks_secrets() -> None:
    cfg = _make_config()
    app = BridgeApp(cfg, plugins=[_DemoPlugin()], discover_entrypoints=False)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        assert app.ai.is_active is False
        with pytest.raises(AiProviderError, match="disabled"):
            await app.ai.chat("Hello?")
    finally:
        await app.shutdown()

    # Read-only assistant mode: executes inspect_configuration, masks secrets, blocks mutations
    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="inspect_configuration",
                        arguments={"section": "destinations"},
                    )
                ],
                model="llama3.2",
                provider="ollama",
            ),
            ModelResponse(
                content="Checked destinations; secrets are safely masked.",
                model="llama3.2",
                provider="ollama",
            ),
        ]
    )
    cfg_assist = _make_config(
        ai=AiConfig(enabled=True, provider="ollama", model="llama3.2", mode="assistant")
    )
    app2 = BridgeApp(cfg_assist, plugins=[_DemoPlugin()], discover_entrypoints=False)
    app2.ai = AiOrchestrator(app2, provider_factory=lambda _p: scripted)
    await app2.startup(start_sources=False, start_interfaces=False)
    try:
        turn = await app2.ai.chat("Inspect my destinations", user_role=Role.ADMIN)
        assert "safely masked" in turn.reply
        assert len(turn.tool_trace) == 1
        assert turn.tool_trace[0]["tool"] == "inspect_configuration"
        # Mutating tools must NOT be exposed in assistant mode
        assert "trigger_route" not in scripted.recorded_tools[0]
        # Verify the secret webhook URL NEVER reached the model tool message
        tool_msg = next(m for m in scripted.recorded_messages[1] if m.role == "tool")
        assert "super-secret-token" not in tool_msg.content
        assert "demo_dest" in tool_msg.content
    finally:
        await app2.shutdown()


@pytest.mark.asyncio
async def test_orchestrator_confirm_mode_proposals_and_rbac() -> None:
    plugin = _DemoPlugin()
    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_trig",
                        name="trigger_route",
                        arguments={
                            "route_id": "demo_route",
                            "dry_run": True,
                            "reason": "Preview demo_route before live send",
                        },
                    )
                ],
                model="gemini-2.5-flash",
                provider="gemini",
            ),
            ModelResponse(
                content="I proposed a dry-run of demo_route for your approval.",
                model="gemini-2.5-flash",
                provider="gemini",
            ),
        ]
    )
    cfg = _make_config(
        ai=AiConfig(
            enabled=True,
            provider="gemini",
            model="gemini-2.5-flash",
            mode="orchestrator_confirm",
        )
    )
    app = BridgeApp(cfg, plugins=[plugin], discover_entrypoints=False)
    app.ai = AiOrchestrator(app, provider_factory=lambda _p: scripted)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        turn = await app.ai.chat("Run a dry-run of demo_route", user_role=Role.OPERATOR)
        assert len(turn.proposals) == 1
        prop_id = turn.proposals[0]["proposal_id"]
        assert turn.proposals[0]["status"] == "pending"
        assert len(plugin.sink.sent) == 0  # Not executed until approved!

        # Member role cannot approve operator action
        with pytest.raises(PermissionError):
            await app.ai.approve_proposal(
                prop_id, approver_role=Role.MEMBER, approver_name="alice"
            )

        # Operator approves -> executes dry-run cleanly
        executed = await app.ai.approve_proposal(
            prop_id, approver_role=Role.OPERATOR, approver_name="ops"
        )
        assert executed.status == "executed"
        assert executed.result is not None
        assert executed.result["route_id"] == "demo_route"
        assert executed.result["dry_run"] is True
        assert len(plugin.sink.sent) == 0  # dry_run does not send live
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_orchestrator_auto_mode_and_pack_context_injection() -> None:
    plugin = _DemoPlugin()
    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_auto",
                        name="trigger_route",
                        arguments={"route_id": "demo_route", "dry_run": True},
                    )
                ],
                model="gpt-4o-mini",
                provider="openai",
            ),
            ModelResponse(
                content="Executed demo_route dry-run automatically.",
                model="gpt-4o-mini",
                provider="openai",
            ),
        ]
    )
    ed_pack = Path("packages/edbridge-elite/src/edbridge_elite/pack").resolve()
    cfg = _make_config(
        ai=AiConfig(
            enabled=True,
            provider="openai",
            model="gpt-4o-mini",
            mode="orchestrator_auto",
            allowed_actions=["trigger_route"],
        )
    )
    app = BridgeApp(cfg, plugins=[plugin], packs=[ed_pack], discover_entrypoints=False)
    app.ai = AiOrchestrator(app, provider_factory=lambda _p: scripted)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        turn = await app.ai.chat("Auto-run demo_route dry-run", user_role=Role.ADMIN)
        assert turn.proposals == []
        assert turn.tool_trace[0]["status"] == "executed"
        # Confirm Bridge Pack assistant_context was injected into the system prompt
        sys_prompt = scripted.recorded_messages[0][0].content
        assert "Elite Dangerous Pack" in sys_prompt
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_provider_adapters_ollama_openai_gemini_anthropic() -> None:
    """Verify HTTP wire formats & headers for all 4 adapters against a local mock server."""
    seen_headers: dict[str, dict[str, str]] = {}

    async def ollama_tags(request: web.Request) -> web.Response:
        return web.json_response({"models": [{"name": "llama3.2:latest"}, {"name": "qwen2.5"}]})

    async def ollama_chat(request: web.Request) -> web.Response:
        body = await request.json()
        assert body["model"] == "llama3.2"
        return web.json_response(
            {
                "model": "llama3.2",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "get_system_status", "arguments": {}}}
                    ],
                },
                "prompt_eval_count": 12,
                "eval_count": 8,
            }
        )

    async def openai_models(request: web.Request) -> web.Response:
        return web.json_response({"data": [{"id": "local-qwen"}, {"id": "gpt-4o-mini"}]})

    async def openai_chat(request: web.Request) -> web.Response:
        seen_headers["openai"] = dict(request.headers)
        return web.json_response(
            {
                "model": "local-qwen",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "OpenAI-compatible hello",
                            "tool_calls": [
                                {
                                    "id": "call_oai_1",
                                    "type": "function",
                                    "function": {
                                        "name": "list_run_history",
                                        "arguments": json.dumps({"limit": 5}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        )

    async def gemini_models(request: web.Request) -> web.Response:
        seen_headers["gemini_models"] = dict(request.headers)
        return web.json_response(
            {
                "models": [
                    {
                        "name": "models/gemini-2.5-flash",
                        "supportedGenerationMethods": ["generateContent"],
                    }
                ]
            }
        )

    async def gemini_generate(request: web.Request) -> web.Response:
        seen_headers["gemini"] = dict(request.headers)
        return web.json_response(
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "Checking status..."},
                                {"functionCall": {"name": "get_system_status", "args": {}}},
                            ],
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 9},
            }
        )

    async def anthropic_messages(request: web.Request) -> web.Response:
        seen_headers["anthropic"] = dict(request.headers)
        return web.json_response(
            {
                "model": "claude-sonnet-4-20250514",
                "content": [
                    {"type": "text", "text": "Inspecting deliveries."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "list_deliveries",
                        "input": {"status": "dead_letter"},
                    },
                ],
                "usage": {"input_tokens": 18, "output_tokens": 11},
            }
        )

    mock_app = web.Application()
    mock_app.router.add_get("/api/tags", ollama_tags)
    mock_app.router.add_post("/api/chat", ollama_chat)
    mock_app.router.add_get("/v1/models", openai_models)
    mock_app.router.add_post("/v1/chat/completions", openai_chat)
    mock_app.router.add_get("/v1beta/models", gemini_models)
    mock_app.router.add_post("/v1beta/models/gemini-2.5-flash:generateContent", gemini_generate)
    mock_app.router.add_post("/v1/messages", anthropic_messages)

    policy = OutboundNetworkPolicy(allow_private_networks=True)
    msgs = [
        ChatMessage(role="system", content="Be concise."),
        ChatMessage(role="user", content="Hi"),
    ]
    tools = [
        ToolDefinition(
            name="get_system_status",
            description="Status",
            parameters={"type": "object", "properties": {}},
        )
    ]

    async with TestServer(mock_app) as server:
        base = str(server.make_url("")).rstrip("/")

        # 1. Ollama
        ollama_cfg = AiConfig(enabled=True, provider="ollama", model="llama3.2", base_url=base)
        ol_models = await OllamaAdapter().list_models(ollama_cfg, policy)
        assert "llama3.2:latest" in ol_models
        ol_resp = await OllamaAdapter().chat(msgs, tools, ollama_cfg, policy)
        assert ol_resp.tool_calls[0].name == "get_system_status"

        # 2. OpenAI-Compatible (LM Studio / OpenRouter / OpenAI)
        oai_cfg = AiConfig(
            enabled=True,
            provider="openai_compatible",
            model="local-qwen",
            base_url=f"{base}/v1",
            api_key="sk-local-test",
        )
        oai_models = await OpenAICompatibleAdapter().list_models(oai_cfg, policy)
        assert "local-qwen" in oai_models
        oai_resp = await OpenAICompatibleAdapter().chat(msgs, tools, oai_cfg, policy)
        assert oai_resp.tool_calls[0].name == "list_run_history"
        assert oai_resp.tool_calls[0].arguments == {"limit": 5}
        assert seen_headers["openai"].get("Authorization") == "Bearer sk-local-test"

        # 3. Gemini (verifies header auth, NOT query string key!)
        gem_cfg = AiConfig(
            enabled=True,
            provider="gemini",
            model="gemini-2.5-flash",
            base_url=f"{base}/v1beta",
            api_key="AIza-test-key",
        )
        gem_models = await GeminiAdapter().list_models(gem_cfg, policy)
        assert "gemini-2.5-flash" in gem_models
        gem_resp = await GeminiAdapter().chat(msgs, tools, gem_cfg, policy)
        assert gem_resp.tool_calls[0].name == "get_system_status"
        assert seen_headers["gemini"].get("x-goog-api-key") == "AIza-test-key"

        # 4. Anthropic
        ant_cfg = AiConfig(
            enabled=True,
            provider="anthropic",
            model="claude-sonnet-4-20250514",
            base_url=base,
            api_key="sk-ant-test",
        )
        ant_resp = await AnthropicAdapter().chat(msgs, tools, ant_cfg, policy)
        assert ant_resp.tool_calls[0].name == "list_deliveries"
        assert ant_resp.tool_calls[0].arguments == {"status": "dead_letter"}
        assert seen_headers["anthropic"].get("x-api-key") == "sk-ant-test"
        assert seen_headers["anthropic"].get("anthropic-version") == "2023-06-01"


@pytest.mark.asyncio
async def test_studio_ai_http_endpoints_config_env_masking_and_proposals(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "app:\n"
        f"  database_path: {(tmp_path / 'ai.db').as_posix()}\n"
        "interfaces:\n"
        "  http:\n"
        "    auth_mode: local\n"
        "destinations:\n"
        "  demo_dest:\n"
        "    plugin: demo_ai.sink\n"
        "    settings: {}\n"
        "routes:\n"
        "  demo_route:\n"
        "    mode: manual\n"
        "    formatter: demo_ai.fmt\n"
        "    destinations: [demo_dest]\n",
        encoding="utf-8",
    )

    from edbridge.core.config import load_config

    cfg = load_config(cfg_file)
    app = BridgeApp(cfg, config_path=cfg_file, plugins=[_DemoPlugin()], discover_entrypoints=False)
    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_http",
                        name="trigger_route",
                        arguments={"route_id": "demo_route", "dry_run": True},
                    )
                ],
                model="gemini-2.5-flash",
                provider="gemini",
            ),
            ModelResponse(
                content="Queued demo_route dry-run proposal.",
                model="gemini-2.5-flash",
                provider="gemini",
            ),
        ]
    )
    app.ai = AiOrchestrator(app, provider_factory=lambda _p: scripted)
    await app.startup(start_sources=False, start_interfaces=False)
    http_app = create_web_app(app)
    try:
        async with TestClient(TestServer(http_app)) as client:
            # 1. Save AI config storing API key safely into .env
            r_put = await client.put(
                "/api/v1/ai/config",
                json={
                    "enabled": True,
                    "provider": "gemini",
                    "model": "gemini-2.5-flash",
                    "mode": "orchestrator_confirm",
                    "api_key": "${TEST_EDB_GEMINI_KEY}",
                    "env_updates": {"TEST_EDB_GEMINI_KEY": "secret-gemini-value-123"},
                },
            )
            assert r_put.status == 200, await r_put.text()
            put_data = await r_put.json()
            assert put_data["ai"]["active"] is True
            assert put_data["ai"]["has_api_key"] is True
            assert "secret-gemini-value-123" not in json.dumps(put_data)
            # Confirm config.yaml holds the placeholder, NOT the raw secret
            raw_yaml = cfg_file.read_text(encoding="utf-8")
            assert "${TEST_EDB_GEMINI_KEY}" in raw_yaml
            assert "secret-gemini-value-123" not in raw_yaml

            # 2. Chat endpoint triggers proposal creation
            r_chat = await client.post(
                "/api/v1/ai/chat",
                json={"prompt": "Please dry-run demo_route"},
            )
            assert r_chat.status == 200, await r_chat.text()
            chat_data = await r_chat.json()
            assert len(chat_data["proposals"]) == 1
            prop_id = chat_data["proposals"][0]["proposal_id"]

            # 3. Approve proposal via HTTP endpoint
            r_app = await client.post(f"/api/v1/ai/proposals/{prop_id}/approve")
            assert r_app.status == 200, await r_app.text()
            app_data = await r_app.json()
            assert app_data["ok"] is True
            assert app_data["proposal"]["status"] == "executed"

            # 4. Skills HTTP API: list, inspect, and toggle a builtin skill
            r_skills = await client.get("/api/v1/ai/skills")
            assert r_skills.status == 200
            sk_data = await r_skills.json()
            skill_ids = [s["skill_id"] for s in sk_data["skills"]]
            assert "diagnostics" in skill_ids
            assert "route-authoring" in skill_ids

            r_detail = await client.get("/api/v1/ai/skills/diagnostics")
            assert r_detail.status == 200
            detail = (await r_detail.json())["skill"]
            assert "get_system_status" in detail["instructions"]

            r_toggle = await client.put(
                "/api/v1/ai/skills/diagnostics", json={"enabled": False}
            )
            assert r_toggle.status == 200
            assert "diagnostics" in app.config.ai.disabled_skills
    finally:
        await app.shutdown()


class _SkilledPlugin(_DemoPlugin):
    plugin_id = "skilled_demo"
    manifest = PluginManifest(
        plugin_id="skilled_demo",
        name="Skilled Demo Plugin",
        version="1.0.0",
        required_permissions=[Permission.EVENT_PUBLISH],
        provides=PluginProvides(
            pollers=["demo_ai.feed"],
            formatters=["demo_ai.fmt"],
            sinks=["demo_ai.sink"],
        ),
        destination_formats={
            "demo_ai.sink": DestinationFormatSpec(display_name="Demo Sink", markup="plain")
        },
        skills=[
            PluginSkillSpec(
                skill_id="telemetry-triage",
                name="Telemetry Triage",
                description="Triage skilled_demo sensor anomalies and thresholds.",
                tags=["telemetry", "sensor", "anomaly"],
                content="# Telemetry Triage\nCheck sensor thresholds and inspect recent runs.",
            )
        ],
    )


@pytest.mark.asyncio
async def test_skills_library_trust_gate_namespacing_and_read_skill_tool(tmp_path: Path) -> None:
    # 1. Registry-level trust gate: tampered always blocked, unsigned blocked in 'verified' mode
    reg = SkillRegistry()
    builtin_ids = {s.skill_id for s in reg.all_skills()}
    assert {"diagnostics", "route-authoring", "report-templates", "pack-onboarding"} <= builtin_ids

    assert (
        reg.register_external_skill(
            source_kind="plugin",
            source_id="untrusted_mod",
            trust_status="unsigned",
            raw_markdown="# Bad\nShould be blocked.",
            local_skill_id="sneaky",
            skill_trust_mode="verified",
        )
        is None
    )
    assert len(reg.rejected) == 1

    assert (
        reg.register_external_skill(
            source_kind="plugin",
            source_id="tampered_mod",
            trust_status="tampered",
            raw_markdown="# Tampered\nAlways blocked.",
            local_skill_id="bad",
            skill_trust_mode="all_enabled",
        )
        is None
    )

    doc = reg.register_external_skill(
        source_kind="plugin",
        source_id="trusted_mod",
        trust_status="publisher_signed",
        raw_markdown="# Playbook\nFollow verified steps.",
        local_skill_id="ops",
        skill_trust_mode="verified",
    )
    assert doc is not None
    assert doc.skill_id == "trusted_mod:ops"

    # 2. Authorized built-in plugin + official Elite Dangerous pack skills load into BridgeApp
    ed_pack = Path("packages/edbridge-elite/src/edbridge_elite/pack").resolve()
    from edbridge.plugins import get_builtin_plugins

    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c_sk",
                        name="read_skill",
                        arguments={"skill_id": "skilled_demo:telemetry-triage"},
                    )
                ],
                model="llama3.2",
                provider="ollama",
            ),
            ModelResponse(
                content="Applied telemetry triage skill.",
                model="llama3.2",
                provider="ollama",
            ),
        ]
    )
    cfg = _make_config(
        ai=AiConfig(
            enabled=True,
            provider="ollama",
            model="llama3.2",
            mode="assistant",
            skill_trust_mode="verified",
        )
    )
    app = BridgeApp(
        cfg,
        plugins=[*get_builtin_plugins(), _SkilledPlugin()],
        packs=[ed_pack],
        discover_entrypoints=False,
    )
    app.ai = AiOrchestrator(app, provider_factory=lambda _p: scripted)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        loaded_ids = {s["skill_id"] for s in app.ai.list_skills()["skills"]}
        assert "diagnostics" in loaded_ids
        assert "skilled_demo:telemetry-triage" in loaded_ids
        assert "elite_dangerous:colonization-ops" in loaded_ids
        assert "elite_dangerous:edmc-setup" in loaded_ids

        # Chat prompt triggers progressive skill match + read_skill tool call
        turn = await app.ai.chat(
            "Help me triage a sensor telemetry anomaly", user_role=Role.MEMBER
        )
        assert "skilled_demo:telemetry-triage" in turn.matched_skills
        assert turn.tool_trace[0]["tool"] == "read_skill"
        assert "Applied telemetry triage skill" in turn.reply
    finally:
        await app.shutdown()

    # 3. Unsigned external plugin is blocked from registering skills in verified mode
    app_ext = BridgeApp(cfg, plugins=[], discover_entrypoints=False)
    app_ext.add_plugin(_SkilledPlugin(), external=True)
    await app_ext.startup(start_sources=False, start_interfaces=False)
    try:
        ext_ids = {s["skill_id"] for s in app_ext.ai.list_skills()["skills"]}
        assert "skilled_demo:telemetry-triage" not in ext_ids
        assert any(r.source_id == "skilled_demo" for r in app_ext.ai.skills.rejected)
    finally:
        await app_ext.shutdown()


@pytest.mark.asyncio
async def test_ai_campaign_scoped_rbac_stale_proposal_and_header_validation(
    tmp_path: Path,
) -> None:
    from edbridge.ai.providers import _sanitize_extra_headers
    from edbridge.core.auth import CampaignMembership, CampaignPermission, User
    from edbridge.core.config import CampaignConfig, TargetEntryConfig

    # 1. CRLF injection in extra_headers is rejected
    with pytest.raises(AiProviderError, match="control character"):
        _sanitize_extra_headers({"X-Test": "ok\r\nX-Injected: bad"})

    # 2. Multi-tenant campaign RBAC isolation in AI read & write tools
    cfg = BridgeConfig(
        app=AppSettings(database_path=":memory:"),
        ai=AiConfig(
            enabled=True,
            provider="ollama",
            model="llama3.2",
            mode="orchestrator_confirm",
            allowed_actions=["trigger_route", "pause_route"],
        ),
        targets={
            "t_alpha": TargetEntryConfig(plugin="demo_ai.feed"),
            "t_beta": TargetEntryConfig(plugin="demo_ai.feed"),
        },
        destinations={
            "d_alpha": DestinationEntryConfig(plugin="demo_ai.sink"),
            "d_beta": DestinationEntryConfig(plugin="demo_ai.sink"),
        },
        routes={
            "r_alpha": RouteEntryConfig(
                mode="manual",
                formatter="demo_ai.fmt",
                destinations=["d_alpha"],
                campaign_id="camp_alpha",
            ),
            "r_beta": RouteEntryConfig(
                mode="manual",
                formatter="demo_ai.fmt",
                destinations=["d_beta"],
                campaign_id="camp_beta",
            ),
        },
        campaigns={
            "camp_alpha": CampaignConfig(
                name="Alpha",
                targets=["t_alpha"],
                destinations=["d_alpha"],
                routes=["r_alpha"],
            ),
            "camp_beta": CampaignConfig(
                name="Beta",
                targets=["t_beta"],
                destinations=["d_beta"],
                routes=["r_beta"],
            ),
        },
    )
    user_alpha = User(
        user_id="u_alpha",
        username="alpha_ops",
        role=Role.OPERATOR,
        memberships={
            "camp_alpha": CampaignMembership(
                campaign_id="camp_alpha",
                permissions=[
                    CampaignPermission.CAMPAIGN_VIEW.value,
                    CampaignPermission.ROUTE_MANAGE.value,
                    CampaignPermission.CARD_SEND.value,
                ],
            )
        },
    )

    scripted = _ScriptedAdapter(
        [
            ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="inspect_configuration", arguments={"section": "all"}),
                    ToolCall(
                        id="c2",
                        name="trigger_route",
                        arguments={"route_id": "r_beta", "dry_run": True},
                    ),
                    ToolCall(
                        id="c3",
                        name="trigger_route",
                        arguments={"route_id": "r_alpha", "dry_run": True},
                    ),
                ],
                model="llama3.2",
                provider="ollama",
            ),
            ModelResponse(content="Done.", model="llama3.2", provider="ollama"),
        ]
    )
    app = BridgeApp(cfg, plugins=[_DemoPlugin()], discover_entrypoints=False)
    app.ai = AiOrchestrator(app, provider_factory=lambda _p: scripted)
    await app.startup(start_sources=False, start_interfaces=False)
    try:
        # Record a run on r_beta to confirm list_run_history filters it out for user_alpha
        await app.trigger_route("r_beta", dry_run=True, triggered_by="admin")

        turn = await app.ai.chat("Inspect and trigger", user=user_alpha)
        # inspect_configuration must NOT leak camp_beta, r_beta, t_beta, or d_beta
        tool_msgs = [m for m in scripted.recorded_messages[1] if m.role == "tool"]
        inspect_payload = json.loads(tool_msgs[0].content)["data"]
        assert list(inspect_payload["campaigns"].keys()) == ["camp_alpha"]
        assert list(inspect_payload["routes"].keys()) == ["r_alpha"]
        assert list(inspect_payload["targets"].keys()) == ["t_alpha"]
        assert list(inspect_payload["destinations"].keys()) == ["d_alpha"]

        # Triggering foreign route r_beta is denied before queuing a proposal
        assert turn.tool_trace[1]["status"] == "denied"
        # Triggering permitted route r_alpha queues a proposal
        assert turn.tool_trace[2]["status"] == "proposed"
        assert len(turn.proposals) == 1
        prop_id = turn.proposals[0]["proposal_id"]

        # list_run_history for user_alpha must hide r_beta runs
        hist = await app.ai._execute_tool(
            "list_run_history", {}, username=user_alpha.username, user_role=user_alpha.role,
            user=user_alpha,
        )
        assert all(r["route_id"] != "r_beta" for r in hist["runs"])

        # 3. Switching AI to read-only assistant mode blocks approving stale pending proposals
        app.config.ai.mode = "assistant"
        with pytest.raises(PermissionError, match="disabled or in read-only assistant mode"):
            await app.ai.approve_proposal(
                prop_id,
                approver_role=user_alpha.role,
                approver_name=user_alpha.username,
                approver=user_alpha,
            )
    finally:
        await app.shutdown()

    # 4. HTTP toggle works for URL-encoded namespaced pack skill IDs (with ':')
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "app:\n  database_path: ':memory:'\nai:\n  enabled: true\n  provider: ollama\n",
        encoding="utf-8",
    )
    ed_pack = Path("packages/edbridge-elite/src/edbridge_elite/pack").resolve()
    from edbridge.core.config import load_config
    from edbridge.plugins import get_builtin_plugins

    app_http = BridgeApp(
        load_config(cfg_path),
        plugins=get_builtin_plugins(),
        packs=[ed_pack],
        config_path=cfg_path,
        discover_entrypoints=False,
    )
    await app_http.startup(start_sources=False, start_interfaces=False)
    web_app = create_web_app(app_http, ui_enabled=False)
    try:
        async with TestClient(TestServer(web_app)) as client:
            r_tog = await client.put(
                "/api/v1/ai/skills/elite_dangerous%3Acolonization-ops",
                json={"enabled": False},
            )
            assert r_tog.status == 200, await r_tog.text()
            body = await r_tog.json()
            assert body["skill_id"] == "elite_dangerous:colonization-ops"
            assert body["enabled"] is False
            assert "elite_dangerous:colonization-ops" in app_http.config.ai.disabled_skills
    finally:
        await app_http.shutdown()
