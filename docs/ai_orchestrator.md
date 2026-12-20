# AI Assistant & Orchestrator Guide

ED-Bridge includes a **100% optional** AI Assistant & Orchestrator subsystem (`config.ai`) that lets operators attach either a **local model** (for complete privacy and zero cloud fees) or an **account-based cloud model** to assist with and orchestrate the framework.

It is **disabled by default** (`ai.enabled: false`) and requires **zero extra Python dependencies** (built on the core `aiohttp` transport with full `OutboundNetworkPolicy` SSRF protection).

---

## Supported Providers

| Provider (`ai.provider`) | Deployment | Default Endpoint | Auth |
| --- | --- | --- | --- |
| `ollama` | Local (Ollama) | `http://127.0.0.1:11434` | None (optional Bearer) |
| `openai_compatible` | Local or Cloud (LM Studio, llama.cpp, vLLM, LocalAI, OpenRouter, Groq, DeepSeek) | `http://127.0.0.1:1234/v1` | Optional Bearer (`${AI_API_KEY}`) |
| `gemini` | Account (Google Gemini) | `https://generativelanguage.googleapis.com/v1beta` | `x-goog-api-key: ${GEMINI_API_KEY}` |
| `openai` | Account (OpenAI) | `https://api.openai.com/v1` | `Authorization: Bearer ${OPENAI_API_KEY}` |
| `anthropic` | Account (Anthropic Claude) | `https://api.anthropic.com` | `x-api-key: ${ANTHROPIC_API_KEY}` |

---

## Operating Modes & Safety Guardrails

Configure `ai.mode` to match your trust posture:

1. **`disabled`** — AI is paused; no outbound model traffic occurs.
2. **`assistant`** *(Read-Only)* — Exposes only read-only inspection tools (`get_system_status`, `list_packs_and_plugins`, `inspect_configuration`, `list_run_history`, `list_deliveries`). Can diagnose errors and draft templates/routes, but cannot execute mutations.
3. **`orchestrator_confirm`** *(Recommended)* — Read-only tools execute automatically so the model gathers live facts; any mutating orchestration tool (`trigger_route`, `pause_route`, `resume_route`, `retry_delivery`, `save_template`, `save_route`) queues a **Pending Proposal** with explicit arguments and rationale for one-click approval in Web Studio.
4. **`orchestrator_auto`** *(Autonomous Allowlist)* — Executes tools listed in `ai.allowed_actions` immediately during orchestration turns, while still enforcing RBAC (`operator` for runtime actions, `admin` for configuration writes).

### Security Properties
- **Secret Masking:** `inspect_configuration` passes through `mask_secrets()` before reaching any model—API keys, webhook URLs, and passwords are never exposed to the LLM.
- **RBAC Enforcement:** Tools and proposal approvals strictly enforce the signed-in user's role (`member`, `operator`, `admin`).
- **SSRF Protection:** Outbound model requests use `safe_request()`. Localhost/LAN endpoints are permitted for local providers in `auth_mode: local`; in `auth_mode: remote`, private hosts must be explicitly allowlisted under `app.network.allowed_hosts`.
- **Sandboxed Tab Isolation:** Third-party Bridge Pack Studio iframe tabs are blocked from calling `/api/v1/ai/*`.

---

## Configuration Examples

### Option A: Local Ollama (Private, No Account Required)

```yaml
ai:
  enabled: true
  provider: ollama
  model: llama3.2
  base_url: http://127.0.0.1:11434
  mode: orchestrator_confirm
```

### Option B: Account-Based Model (Google Gemini / OpenAI / Anthropic)

Store the key in `.env` (never commit raw keys to `config.yaml`):

```env
GEMINI_API_KEY=your-api-key-here
```

```yaml
ai:
  enabled: true
  provider: gemini
  model: gemini-2.5-flash
  api_key: ${GEMINI_API_KEY}
  mode: orchestrator_confirm
  allowed_actions:
    - trigger_route
    - pause_route
    - resume_route
    - retry_delivery
```

---

## Bridge Pack Domain Context

Any installed **Bridge Pack** can optionally declare `overrides.assistant_context` in `bridge-pack.yaml`. When enabled, Core automatically layers active pack instructions into the AI model's system prompt so it understands your domain's terminology, companions, and workflows without hardcoding domain logic into Core.

---

## CLI Usage

```bash
# Check configured AI provider, mode, and tools
edbridge ai status

# Verify connectivity to your local or account model
edbridge ai check

# Discover available models from the configured endpoint
edbridge ai models

# Run a one-shot prompt from the terminal
edbridge ai ask "Summarize my active routes and check for dead-letter deliveries"
```
