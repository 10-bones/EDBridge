"""Optional AI Assistant, Orchestrator, and Skills Library subsystem.

Lives cleanly outside ``edbridge.core`` so the deterministic event bridge core
remains minimal and dependency-light, while operators can optionally attach any
local (Ollama, LM Studio, vLLM, llama.cpp) or account-based (Gemini, OpenAI,
Anthropic, OpenRouter) model backed by internal + authorized plugin skills.
"""

from edbridge.ai.orchestrator import (
    MUTATING_ACTION_CATALOG,
    ActionProposal,
    AiOrchestrator,
    OrchestratorTurnResult,
)
from edbridge.ai.providers import (
    PROVIDER_PRESETS,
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
    resolve_ai_base_url,
    resolve_ai_network_policy,
    resolve_provider_adapter,
)
from edbridge.ai.skills import (
    RejectedSkillRecord,
    SkillDocument,
    SkillRegistry,
    parse_skill_markdown,
)

__all__ = [
    "ActionProposal",
    "AiOrchestrator",
    "AiProviderAdapter",
    "AiProviderError",
    "AnthropicAdapter",
    "ChatMessage",
    "GeminiAdapter",
    "MUTATING_ACTION_CATALOG",
    "ModelResponse",
    "OllamaAdapter",
    "OpenAICompatibleAdapter",
    "OrchestratorTurnResult",
    "PROVIDER_PRESETS",
    "RejectedSkillRecord",
    "SkillDocument",
    "SkillRegistry",
    "ToolCall",
    "ToolDefinition",
    "parse_skill_markdown",
    "resolve_ai_base_url",
    "resolve_ai_network_policy",
    "resolve_provider_adapter",
]
