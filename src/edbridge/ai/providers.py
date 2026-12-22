"""Pluggable local and account-based AI model provider adapters.

Zero extra third-party SDK dependencies: speaks standard HTTP JSON protocols via
``aiohttp`` while enforcing ED-Bridge's ``OutboundNetworkPolicy`` SSRF guards.

Supported providers:
- ``ollama``            — Local Ollama server (/api/chat, /api/tags)
- ``openai_compatible`` — LM Studio, llama.cpp, vLLM, LocalAI, OpenRouter, Groq, etc.
- ``openai``            — OpenAI account API (/v1/chat/completions, /v1/models)
- ``gemini``            — Google Gemini account API (generateContent, /models)
- ``anthropic``         — Anthropic Claude account API (/v1/messages, /v1/models)
"""

from __future__ import annotations

import json
import logging
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

import aiohttp

from edbridge.core.config import AiConfig, OutboundNetworkPolicy
from edbridge.core.net import safe_request

logger = logging.getLogger(__name__)


class AiProviderError(RuntimeError):
    """Raised when an attached AI model provider fails or returns an invalid payload."""


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "ollama": {
        "provider": "ollama",
        "label": "Ollama (Local)",
        "kind": "local",
        "default_base_url": "http://127.0.0.1:11434",
        "default_model": "llama3.2",
        "requires_api_key": False,
        "api_key_env_hint": "",
        "description": "Run local open-weights models privately on this machine or LAN.",
    },
    "openai_compatible": {
        "provider": "openai_compatible",
        "label": "OpenAI-Compatible (LM Studio / vLLM / OpenRouter)",
        "kind": "local_or_account",
        "default_base_url": "http://127.0.0.1:1234/v1",
        "default_model": "local-model",
        "requires_api_key": False,
        "api_key_env_hint": "AI_API_KEY",
        "description": (
            "Any local or hosted OpenAI-compatible server (LM Studio, llama.cpp, vLLM, "
            "OpenRouter, Groq, Together, DeepSeek)."
        ),
    },
    "gemini": {
        "provider": "gemini",
        "label": "Google Gemini (Account)",
        "kind": "account",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
        "requires_api_key": True,
        "api_key_env_hint": "GEMINI_API_KEY",
        "description": "Account-based Google Gemini API with native tool calling.",
    },
    "openai": {
        "provider": "openai",
        "label": "OpenAI (Account)",
        "kind": "account",
        "default_base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "requires_api_key": True,
        "api_key_env_hint": "OPENAI_API_KEY",
        "description": "Account-based OpenAI Chat Completions API with function calling.",
    },
    "anthropic": {
        "provider": "anthropic",
        "label": "Anthropic Claude (Account)",
        "kind": "account",
        "default_base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-4-20250514",
        "requires_api_key": True,
        "api_key_env_hint": "ANTHROPIC_API_KEY",
        "description": "Account-based Anthropic Messages API with tool use.",
    },
}


@dataclass(frozen=True)
class ToolDefinition:
    """Typed framework tool exposed to an attached AI model."""

    name: str
    description: str
    parameters: dict[str, Any]
    mutating: bool = False
    required_role: Literal["member", "operator", "admin"] = "member"


@dataclass
class ToolCall:
    """Normalized tool invocation requested by an AI model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatMessage:
    """Provider-agnostic chat turn."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""


@dataclass
class ModelResponse:
    """Normalized response from any local or account-based AI provider."""

    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    provider: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


def resolve_ai_base_url(config: AiConfig) -> str:
    raw = (config.base_url or "").strip().rstrip("/")
    if raw:
        return raw
    preset = PROVIDER_PRESETS.get(config.provider, {})
    return str(preset.get("default_base_url", "")).rstrip("/")


def resolve_ai_network_policy(
    config: AiConfig,
    base_policy: OutboundNetworkPolicy,
    *,
    auth_mode: str = "local",
) -> OutboundNetworkPolicy:
    """Allow loopback endpoints (localhost/127.0.0.1/::1) for local AI providers in local mode.

    Never widens access to full RFC1918 LAN or cloud-metadata ranges; LAN endpoints
    must be explicitly allowlisted via ``app.network.allowed_hosts``.
    """
    if (
        config.allow_local_endpoint
        and config.provider in ("ollama", "openai_compatible")
        and auth_mode != "remote"
    ):
        existing = list(base_policy.allowed_hosts)
        for host in ("localhost", "127.0.0.1", "::1"):
            if host not in existing:
                existing.append(host)
        return base_policy.model_copy(update={"allowed_hosts": existing})
    return base_policy


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": raw}
    return {}


def _build_timeout(config: AiConfig) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=max(5.0, float(config.timeout_seconds)))


def _sanitize_extra_headers(extra_headers: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for raw_k, raw_v in (extra_headers or {}).items():
        k = str(raw_k).strip()
        v = str(raw_v)
        if not k:
            continue
        if any(ch in k for ch in ("\r", "\n", "\x00")) or any(
            ch in v for ch in ("\r", "\n", "\x00")
        ):
            raise AiProviderError(f"Invalid control character in AI extra header '{k}'")
        clean[k] = v
    return clean


async def _read_error_text(resp: aiohttp.ClientResponse) -> str:
    try:
        text = await resp.text()
    except Exception:
        return f"HTTP {resp.status}"
    text = text.strip()
    if len(text) > 500:
        text = text[:500] + "..."
    return f"HTTP {resp.status}: {text}" if text else f"HTTP {resp.status}"


class AiProviderAdapter(ABC):
    """Abstract transport adapter for local or account-based AI providers."""

    provider_id: str

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        """Send a multi-turn conversation (with optional tools) to the attached model."""

    async def list_models(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> list[str]:
        """Discover available model identifiers from the provider if supported."""
        return [config.model] if config.model else []

    async def health_check(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> dict[str, Any]:
        """Verify reachability and credentials for the configured model provider."""
        models = await self.list_models(config, network_policy)
        return {
            "ok": True,
            "provider": config.provider,
            "base_url": resolve_ai_base_url(config),
            "model": config.model,
            "models_found": len(models),
            "sample_models": models[:12],
        }


class OllamaAdapter(AiProviderAdapter):
    """Local Ollama REST adapter (/api/chat + /api/tags)."""

    provider_id = "ollama"

    async def list_models(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> list[str]:
        base = resolve_ai_base_url(config)
        headers = _sanitize_extra_headers(config.extra_headers)
        if config.api_key:
            headers.setdefault("Authorization", f"Bearer {config.api_key}")
        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session, "GET", f"{base}/api/tags", headers=headers, policy=network_policy
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(f"Ollama /api/tags failed ({await _read_error_text(resp)})")
            data = await resp.json()
        models = [
            str(m.get("name", "")).strip()
            for m in (data.get("models") or [])
            if isinstance(m, dict) and m.get("name")
        ]
        return sorted(set(models))

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        base = resolve_ai_base_url(config)
        payload_messages: list[dict[str, Any]] = []
        for msg in messages:
            entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.role == "assistant" and msg.tool_calls:
                entry["tool_calls"] = [
                    {"function": {"name": tc.name, "arguments": tc.arguments}}
                    for tc in msg.tool_calls
                ]
            if msg.role == "tool" and msg.name:
                entry["tool_name"] = msg.name
            payload_messages.append(entry)

        body: dict[str, Any] = {
            "model": config.model,
            "messages": payload_messages,
            "stream": False,
            "options": {
                "temperature": config.temperature,
                "num_predict": config.max_tokens,
            },
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]

        headers = {
            "Content-Type": "application/json",
            **_sanitize_extra_headers(config.extra_headers),
        }
        if config.api_key:
            headers.setdefault("Authorization", f"Bearer {config.api_key}")

        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session,
                "POST",
                f"{base}/api/chat",
                json=body,
                headers=headers,
                policy=network_policy,
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(f"Ollama /api/chat failed ({await _read_error_text(resp)})")
            data = await resp.json()

        msg_obj = data.get("message") or {}
        tool_calls: list[ToolCall] = []
        for raw_tc in msg_obj.get("tool_calls") or []:
            fn = raw_tc.get("function") or {}
            name = str(fn.get("name", "")).strip()
            if name:
                tool_calls.append(
                    ToolCall(
                        id=str(raw_tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                        name=name,
                        arguments=_parse_json_args(fn.get("arguments")),
                    )
                )

        return ModelResponse(
            content=str(msg_obj.get("content") or ""),
            tool_calls=tool_calls,
            model=str(data.get("model") or config.model),
            provider=config.provider,
            usage={
                "prompt_tokens": data.get("prompt_eval_count", 0),
                "completion_tokens": data.get("eval_count", 0),
            },
        )


class OpenAICompatibleAdapter(AiProviderAdapter):
    """Adapter for OpenAI and OpenAI-compatible local/cloud servers."""

    provider_id = "openai_compatible"

    def _headers(self, config: AiConfig) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            **_sanitize_extra_headers(config.extra_headers),
        }
        if config.api_key:
            headers.setdefault("Authorization", f"Bearer {config.api_key}")
        elif config.provider == "openai":
            raise AiProviderError(
                "OpenAI provider requires an api_key (configure ${OPENAI_API_KEY} in AI settings)"
            )
        return headers

    async def list_models(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> list[str]:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)
        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session, "GET", f"{base}/models", headers=headers, policy=network_policy
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(f"GET /models failed ({await _read_error_text(resp)})")
            data = await resp.json()
        models = [
            str(item.get("id", "")).strip()
            for item in (data.get("data") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        return sorted(set(models))

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)
        payload_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                payload_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "call_0",
                        "content": msg.content,
                    }
                )
            elif msg.role == "assistant" and msg.tool_calls:
                payload_messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            else:
                payload_messages.append({"role": msg.role, "content": msg.content})

        body: dict[str, Any] = {
            "model": config.model,
            "messages": payload_messages,
            "temperature": config.temperature,
            "max_tokens": config.max_tokens,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]
            body["tool_choice"] = "auto"

        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session,
                "POST",
                f"{base}/chat/completions",
                json=body,
                headers=headers,
                policy=network_policy,
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(
                    f"Chat completions failed ({await _read_error_text(resp)})"
                )
            data = await resp.json()

        choices = data.get("choices") or []
        if not choices:
            raise AiProviderError("Provider returned empty choices list")
        msg_obj = choices[0].get("message") or {}
        tool_calls: list[ToolCall] = []
        for raw_tc in msg_obj.get("tool_calls") or []:
            fn = raw_tc.get("function") or {}
            name = str(fn.get("name", "")).strip()
            if name:
                tool_calls.append(
                    ToolCall(
                        id=str(raw_tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                        name=name,
                        arguments=_parse_json_args(fn.get("arguments")),
                    )
                )

        return ModelResponse(
            content=str(msg_obj.get("content") or ""),
            tool_calls=tool_calls,
            model=str(data.get("model") or config.model),
            provider=config.provider,
            usage=dict(data.get("usage") or {}),
        )


class GeminiAdapter(AiProviderAdapter):
    """Google Gemini REST API adapter using x-goog-api-key header authentication."""

    provider_id = "gemini"

    def _headers(self, config: AiConfig) -> dict[str, str]:
        if not config.api_key:
            raise AiProviderError(
                "Gemini provider requires an api_key (configure ${GEMINI_API_KEY} in AI settings)"
            )
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": config.api_key,
            **_sanitize_extra_headers(config.extra_headers),
        }

    async def list_models(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> list[str]:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)
        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session, "GET", f"{base}/models", headers=headers, policy=network_policy
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(f"Gemini GET /models failed ({await _read_error_text(resp)})")
            data = await resp.json()
        models: list[str] = []
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(item.get("name", "")).strip()
            if name.startswith("models/"):
                name = name[len("models/") :]
            if name:
                models.append(name)
        return sorted(set(models))

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)

        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                if msg.content.strip():
                    system_parts.append(msg.content.strip())
            elif msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif msg.role == "tool":
                parsed_resp = _parse_json_args(msg.content)
                fn_part = {
                    "functionResponse": {
                        "name": msg.name or "tool",
                        "response": {"result": parsed_resp},
                    }
                }
                if (
                    contents
                    and contents[-1].get("role") == "user"
                    and contents[-1].get("parts")
                    and "functionResponse" in contents[-1]["parts"][0]
                ):
                    contents[-1]["parts"].append(fn_part)
                else:
                    contents.append({"role": "user", "parts": [fn_part]})

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": config.temperature,
                "maxOutputTokens": config.max_tokens,
            },
        }
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in tools
                    ]
                }
            ]

        model_id = config.model.strip()
        if model_id.startswith("models/"):
            model_id = model_id[len("models/") :]
        url = f"{base}/models/{model_id}:generateContent"

        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session, "POST", url, json=body, headers=headers, policy=network_policy
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(
                    f"Gemini generateContent failed ({await _read_error_text(resp)})"
                )
            data = await resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise AiProviderError("Gemini returned no candidates")
        parts_out = (candidates[0].get("content") or {}).get("parts") or []
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        for part in parts_out:
            if not isinstance(part, dict):
                continue
            if "text" in part and part["text"]:
                text_chunks.append(str(part["text"]))
            if "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                name = str(fc.get("name", "")).strip()
                if name:
                    tool_calls.append(
                        ToolCall(
                            id=f"call_{uuid.uuid4().hex[:10]}",
                            name=name,
                            arguments=_parse_json_args(fc.get("args")),
                        )
                    )

        usage_meta = data.get("usageMetadata") or {}
        return ModelResponse(
            content="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            model=model_id,
            provider=config.provider,
            usage={
                "prompt_tokens": usage_meta.get("promptTokenCount", 0),
                "completion_tokens": usage_meta.get("candidatesTokenCount", 0),
            },
        )


class AnthropicAdapter(AiProviderAdapter):
    """Anthropic Claude Messages API adapter (/v1/messages)."""

    provider_id = "anthropic"

    def _headers(self, config: AiConfig) -> dict[str, str]:
        if not config.api_key:
            raise AiProviderError(
                "Anthropic provider requires an api_key "
                "(configure ${ANTHROPIC_API_KEY} in AI settings)"
            )
        return {
            "Content-Type": "application/json",
            "x-api-key": config.api_key,
            "anthropic-version": "2023-06-01",
            **_sanitize_extra_headers(config.extra_headers),
        }

    async def list_models(
        self,
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> list[str]:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)
        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session, "GET", f"{base}/v1/models", headers=headers, policy=network_policy
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(
                    f"Anthropic GET /v1/models failed ({await _read_error_text(resp)})"
                )
            data = await resp.json()
        models = [
            str(item.get("id", "")).strip()
            for item in (data.get("data") or [])
            if isinstance(item, dict) and item.get("id")
        ]
        return sorted(set(models))

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition],
        config: AiConfig,
        network_policy: OutboundNetworkPolicy,
    ) -> ModelResponse:
        base = resolve_ai_base_url(config)
        headers = self._headers(config)

        system_parts: list[str] = []
        payload_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                if msg.content.strip():
                    system_parts.append(msg.content.strip())
            elif msg.role == "user":
                payload_messages.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                if blocks:
                    payload_messages.append({"role": "assistant", "content": blocks})
            elif msg.role == "tool":
                tool_block = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id or "call_0",
                    "content": msg.content,
                }
                if (
                    payload_messages
                    and payload_messages[-1].get("role") == "user"
                    and isinstance(payload_messages[-1].get("content"), list)
                    and payload_messages[-1]["content"]
                    and payload_messages[-1]["content"][0].get("type") == "tool_result"
                ):
                    payload_messages[-1]["content"].append(tool_block)
                else:
                    payload_messages.append({"role": "user", "content": [tool_block]})

        body: dict[str, Any] = {
            "model": config.model,
            "max_tokens": config.max_tokens,
            "temperature": config.temperature,
            "messages": payload_messages,
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        if tools:
            body["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        async with (
            aiohttp.ClientSession(timeout=_build_timeout(config)) as session,
            safe_request(
                session,
                "POST",
                f"{base}/v1/messages",
                json=body,
                headers=headers,
                policy=network_policy,
            ) as resp,
        ):
            if resp.status >= 400:
                raise AiProviderError(
                    f"Anthropic /v1/messages failed ({await _read_error_text(resp)})"
                )
            data = await resp.json()

        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                text_chunks.append(str(block["text"]))
            elif btype == "tool_use":
                name = str(block.get("name", "")).strip()
                if name:
                    tool_calls.append(
                        ToolCall(
                            id=str(block.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                            name=name,
                            arguments=_parse_json_args(block.get("input")),
                        )
                    )

        usage = data.get("usage") or {}
        return ModelResponse(
            content="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            model=str(data.get("model") or config.model),
            provider=config.provider,
            usage={
                "prompt_tokens": usage.get("input_tokens", 0),
                "completion_tokens": usage.get("output_tokens", 0),
            },
        )


def resolve_provider_adapter(provider: str) -> AiProviderAdapter:
    """Return the transport adapter instance for a configured AI provider."""
    if provider == "ollama":
        return OllamaAdapter()
    if provider in ("openai_compatible", "openai"):
        return OpenAICompatibleAdapter()
    if provider == "gemini":
        return GeminiAdapter()
    if provider == "anthropic":
        return AnthropicAdapter()
    raise AiProviderError(f"Unsupported AI provider '{provider}'")
