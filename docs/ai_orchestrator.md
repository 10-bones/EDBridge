# AI Assistant & Orchestrator Guide

ED-Bridge includes a **100% optional** AI Assistant, Orchestrator, and Skills Library subsystem located in its own dedicated package (`src/edbridge/ai/`) outside `src/edbridge/core/`. Operators can attach either a **local model** (for complete privacy and zero cloud fees) or an **account-based cloud model** to assist with and orchestrate the framework.

It is **disabled by default** (`ai.enabled: false`) and requires **zero extra Python dependencies** (built on the core `aiohttp` transport with full `OutboundNetworkPolicy` SSRF protection).

## Package Layout

```text
src/edbridge/ai/
├── __init__.py
├── providers.py        # Local & account-based model adapters
├── orchestrator.py     # AiOrchestrator, RBAC tool loop, PendingProposal workflow
├── skills.py           # SkillRegistry, SKILL.md parser, trust gate, progressive matcher
└── builtin_skills/     # Internal domain-agnostic Core skills (SKILL.md)
    ├── diagnostics/SKILL.md
    ├── route-authoring/SKILL.md
    ├── report-templates/SKILL.md
    └── pack-onboarding/SKILL.md
```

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
3. **`orchestrator_confirm`** *(Recommended)* — Read-only tools execute automatically so the model gathers live facts; any mutating orchestration tool (`trigger_route`, `pause_route`, `resume_route`, `retry_delivery`, `reconcile_delivery`, `save_template`, `save_route`) queues a **Pending Proposal** with explicit arguments and rationale for one-click approval in Web Studio.
4. **`orchestrator_auto`** *(Autonomous Allowlist)* — Executes tools listed in `ai.allowed_actions` immediately during orchestration turns, while still enforcing RBAC (`operator` for runtime actions, `admin` for configuration writes). **`reconcile_delivery` is always queued for human approval** regardless of mode (requiring `admin` role) so `uncertain` deliveries are never resent or marked delivered without operator verification; `action: "mark_delivered"` also supports an optional verified `external_message_id` to bind future `update_or_create` PATCH updates.

### Security Properties
- **Secret Masking:** `inspect_configuration` passes through `mask_secrets()` before reaching any model—API keys, webhook URLs, and passwords are never exposed to the LLM.
- **Role & Workspace-Scoped RBAC:** Tools, run/delivery queries, and proposal approvals enforce both global role (`member`, `operator`, `admin`) and per-workspace/campaign memberships for non-admin users so tenants cannot read or trigger routes outside their permitted workspaces.
- **Live Mode Enforcement on Proposals:** Pending proposals cannot be approved if AI is later disabled (`ai.enabled: false`) or switched to read-only `assistant` mode.
- **Serialized Config Persistence:** Configuration mutations (`save_template`, `save_route`) share `BridgeApp.config_lock` with Web Studio HTTP routes.
- **SSRF & Header Protection:** Outbound model requests use `safe_request()` and reject control characters in `extra_headers`. Localhost/LAN endpoints are permitted for local providers in `auth_mode: local`; in `auth_mode: remote`, private hosts must be explicitly allowlisted under `app.network.allowed_hosts`.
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

## Internal & Authorized Plugin Skills Library

ED-Bridge maintains an internal **Skills Library** (`SkillRegistry`) using standard `SKILL.md` files (YAML frontmatter + Markdown playbooks):

- **Internal Core Skills (`src/edbridge/ai/builtin_skills/`):** Always loaded, 100% domain-agnostic (`diagnostics`, `route-authoring`, `report-templates`, `pack-onboarding`), and protected from being overwritten.
- **Authorized Bridge Pack Skills (`bridge-pack.yaml` → `server.skills`):** Packs bundle domain-specific playbooks under `server/skills/<skill-id>/SKILL.md` (cryptographically covered by `tree_sha256` and `bridge-pack.sig.json`) and register under `<pack_id>:<skill_id>`.
- **Authorized Plugin Skills (`PluginManifest.skills`):** Standalone plugins can declare `PluginSkillSpec` entries (file inside the plugin package or inline Markdown) registered under `<plugin_id>:<skill_id>`.
- **Progressive Loading for Small Local Models:** The system prompt includes a compact **Skill Index**, auto-attaches up to `ai.max_auto_skills` matched skills for the current turn, and exposes `list_skills` / `read_skill(skill_id)` tools so models load detailed instructions only when needed.

### Skill Authorization Policy (`ai.skill_trust_mode`)
- **`verified` *(Default)*** — Only internal built-in skills, installed Python wheel entry-point packs/plugins, or cryptographically verified (`publisher_signed` Ed25519 / `signed` local HMAC) plugins & packs can add skills. Unsigned drop-in directory plugins/packs are blocked and logged in the admin Skills Library audit panel.
- **`all_enabled`** — Allows non-tampered enabled plugins/packs to contribute skills (useful during local development). **Tampered sources are always blocked in every mode.**

### Managing Skills
- **Web Studio:** Configuration → **AI Model** → **Internal & Authorized Plugin Skills Library** (inspect `SKILL.md`, see trust badges & blocked skills, and enable/disable individual skills).
- **CLI:** `edbridge ai skills`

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

# List internal and authorized plugin/pack AI skills
edbridge ai skills

# Run a one-shot prompt from the terminal
edbridge ai ask "Summarize my active routes and check for dead-letter deliveries"
```
