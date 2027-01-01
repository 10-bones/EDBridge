# ED-Bridge Architecture Specification (v3.5)

> **Status:** Current implemented architecture (v3.5.0+ — Pure Domain-Neutral Core v1.0 with 8 Universal Connectors, Standalone `edbridge-matrix` Pack, Self-Contained Multi-File Bridge Packs with Zero-`.pyc` Loader, Guided First-Run Pack Store & Pack Updates, Dedicated Deliveries & History View, Outbox-First Single-Sender Delivery, WAL-Safe Backup/Restore & Scrubbed Diagnostics, Discord App Bot & Action Buttons, Distributed Plugins, Pluggable Web Studio, Local Dev Stack, and Isolated AI Orchestrator + Skills Library).
> **Companion Guides:** [User Guide (Install, Plugins & Editor)](user_guide.md) · [Bridge Pack Format v1.0](pack_format.md) · [Public Plugin SDK (`edbridge.sdk`)](plugin_sdk.md) · [AI Assistant & Orchestrator](ai_orchestrator.md)

---

## 1. Vision & Core Principles

**ED-Bridge** is an open-source (**MIT**), domain-agnostic, plugin-driven event bridge, scheduler, visual mail-merge report studio, and optional AI orchestrator. While its flagship reference pack targets **Elite Dangerous**, **Raven Colonial**, **EDMC**, **Inara**, **EDSM**, and **Discord**, the Core runtime, Web Studio shell, and AI subsystem contain **zero domain- or destination-specific hardcoding** (enforced automatically in CI by `tests/core/test_core_isolation.py`).

### Architectural Pillars

1. **Domain-Agnostic Core First (`src/edbridge/core/`):** Core understands only generic *Targets*, *Events*, *Core Traits*, *Timers*, *Routes*, *Report Templates*, *Delivery Outbox*, *Bridge Packs*, *Plugins*, *Workspaces/Campaigns*, and *Access Interfaces*.
2. **Five Cleanly Separated Layers:**
   * **Core Engine (`src/edbridge/core/`):** Event bus, permissioned timer service, pipeline & durable delivery retry outbox, registries, manifest alignment, cryptographic trust & SSRF network policy, Bridge Pack loader, SQLite state store, and `BridgeApp` control facade.
   * **Public Plugin SDK (`src/edbridge/sdk/`):** Stable v1.0 authoring surface (`BridgePlugin`, `SimplePlugin`, decorators, contract verifier, subprocess worker, remote JSON-RPC server, and project scaffolding).
   * **Plugins & Bridge Packs (`src/edbridge/plugins/`, `packages/edbridge-elite/`, `packs/`):** Discrete server-side adapters (in-process, OS subprocess, or remote HTTP microservice) and published **Bridge Packs (v1.0)** bundling server plugins, CSP-sandboxed Studio tabs, client companions, event schemas, starter recipes, AI skills, and UI branding/vocabulary overrides.
   * **Isolated AI Subsystem (`src/edbridge/ai/`):** 100% optional local or account-based AI Assistant & Orchestrator with an internal `SKILL.md` **Skills Library** extensible by cryptographically authorized plugins and Bridge Packs.
   * **Access Interfaces (`src/edbridge/interfaces/`, `web/`):** Decoupled CLI (`edbridge`), HTTP Control/Studio/Ingest API (`aiohttp`), and browser-first React + TypeScript Web Studio operating strictly through `BridgeApp`.
3. **Defense-in-Depth Security:** RFC 8032 Ed25519 publisher signatures (plugins & whole pack trees), local HKDF+HMAC trust pins, ephemeral per-session EventBus MACs, CNCF CloudEvents 1.0 + Standard Webhooks v1 (`whsec_`), mode-aware SSRF protection (`core/net.py`), `scrypt` + `HttpOnly` sessions, campaign-scoped RBAC, CSP-sandboxed iframe tabs & editors, and secret masking before any model or browser response.
4. **Unified Execution Modes:** Every route supports **Event-driven** (immediate or debounced), **Timed** (cron/interval pull cycles or batched digests), and **Manual** (one-click Web Studio, CLI, HTTP API, or approved AI proposal) execution—with non-destructive `--dry-run` previews.

---

## 2. System Topology

```mermaid
flowchart LR
    subgraph Interfaces["Access Interfaces Layer"]
        CLI["CLI (edbridge)"]
        STUDIO["React Web Studio (Vocabulary + Pluggable Editors + Sandboxed Tabs)"]
        HTTP["HTTP REST, Studio & CloudEvents Ingest API"]
    end

    subgraph AI["Isolated AI Subsystem (src/edbridge/ai/)"]
        ORCH["AiOrchestrator (RBAC Tool Loop + Pending Proposals)"]
        SKILLS["Skills Library (builtin_skills + Authorized Pack/Plugin SKILL.md)"]
        PROV["Local & Account Providers (Ollama, OpenAI-Compat, Gemini, OpenAI, Anthropic)"]
    end

    subgraph Core["Abstract Bridge Core (src/edbridge/core/)"]
        APP["BridgeApp (Control Facade + Shared Config Lock)"]
        PACKS["PackRegistry (Bridge Packs v1.0 + Ed25519 + Overrides)"]
        PERM["Permission Guard & Scoped Contexts"]
        TIMERS["Core Timer Service (Cron / Interval / Oneshot)"]
        BUS["Signed Async EventBus (HKDF + HMAC-SHA256)"]
        SCHED["Route Scheduler (Event / Timed / Manual)"]
        PIPE["Pipeline (Filter -> Enrich -> Format -> Fan-Out)"]
        OUTBOX["Delivery Retry & Dead-Letter Outbox"]
        TREG["Target & Type Registries"]
        PREG["Plugin Registry + Alignment + Trust"]
        NET["Outbound SSRF Network Policy (core/net.py)"]
        STATE[("SQLite State Store (WAL)")]
    end

    subgraph Runtimes["Plugin Runtimes & Bridge Packs"]
        INPROC["In-Process Built-in & Pack Plugins"]
        SUBP["Subprocess Plugins (HMAC JSON-RPC 2.0 over stdio)"]
        REMOTE["Remote Microservice Plugins (Standard Webhooks JSON-RPC HTTP)"]
        EDPACK["Official Pack: packages/edbridge-elite/ (EDMC Companion + Builds Tab + Skills)"]
    end

    CLI --> APP
    STUDIO --> HTTP
    HTTP --> APP
    EDPACK -->|"Companions, Tabs, Overrides, Skills"| PACKS
    EDPACK -.->|"Immutable Companion ZIP + Personal Config"| STUDIO

    APP <--> ORCH
    ORCH <--> SKILLS
    ORCH --> PROV
    PROV --> NET

    APP --> PACKS
    APP --> SCHED
    APP --> TIMERS
    APP --> TREG
    APP --> PREG
    APP --> STATE

    PERM -.-> INPROC
    PERM -.-> SUBP
    PERM -.-> REMOTE

    INPROC -->|"Signed InternalEvent"| BUS
    SUBP -->|"JSON-RPC"| PREG
    REMOTE -->|"Signed HTTP RPC"| NET
    TIMERS --> SCHED
    BUS --> SCHED
    SCHED --> PIPE
    PIPE --> OUTBOX
    OUTBOX <--> STATE
    PIPE --> NET
```

---

## 3. Core Engine Layer (`src/edbridge/core/`)

### 3.1 Normalized Data Contracts & Five-Layer Core Traits (`events.py`, `schema.py`)

All internal communication uses strict **Pydantic v2** models with timezone-aware UTC timestamps and composable **Core Traits** (`ActorTrait`, `LocationTrait`, `QuantityTrait`, `InventoryTrait`, `ProgressTrait`, `StatusTrait`, `TickTrait`):

1. **`SourceRecord` (Ingress):** Raw plugin event/poll output with initial traits, untouched `raw` payload, and per-batch `ingest_options` (`auto_record`, `auto_post`).
2. **`InternalEvent` / `BridgeEvent` (Canonical):** UUIDv4 `event_id`, namespaced `event_type`, `source_id`, `target_id`, `trigger_mode` (`event_driven` | `timed` | `manual`), `traits`, subtype `data`, `context` (namespaced by enricher), `metadata`, and bidirectional **CNCF CloudEvents 1.0** conversion (`to_cloudevent()` / `from_cloudevent()`).
3. **`EntityState` & `ReportDataset` (Usage):** Latest entity snapshot for dashboards/diffing, plus 1..N event batches with window timestamps and precomputed aggregates for templates.
4. **`SyncMutation` (Write-Back):** Typed machine-to-machine mutation (`contribute` | `patch` | `complete` | `upsert`, `target_ref`, `payload`, `idempotency_key`) used by `MutationSink` implementations (such as `raven_colonial.recorder`).
5. **`OutboundMessage` → Sink-Native Payload (Destination):** Destination-agnostic message (`title`, `body`/`description`, `fields`, `severity`, `color`, `url`, `footer`, `post_mode`: `create` | `update_or_create`, `update_key`, `actions`, `extensions`) rendered privately by each `EventSink` within its declared `DestinationFormatSpec`.

Plugins register named subtypes (`TypeDescriptor`) in `TypeRegistry` for automatic trait filtering and live field discovery in the Report Builder.

### 3.2 Permission & Capability Model (`permissions.py`)

Plugins and access interfaces never receive unrestricted internal references. Each receives a `PluginContext` or `InterfaceContext` wrapped by `PermissionGuard` enforcing explicit grants from `config.yaml` (defaulting to the plugin's declared `default_permissions`):

| Permission | Scope / Capability |
| :--- | :--- |
| `timer.spawn` | Request, pause, resume, and cancel timers owned by this plugin/interface. |
| `timer.manage_all` | Inspect or control timers owned by other components (Access Interfaces). |
| `event.publish` | Emit signed `InternalEvent` instances onto the `EventBus`. |
| `event.subscribe` | Subscribe to `InternalEvent` topic patterns on the `EventBus`. |
| `state.read` / `state.write` | Read/write SQLite key-value state isolated to the caller's `owner_id` namespace. |
| `target.read` / `target.manage` | Inspect or dynamically register/unregister targets in `TargetRegistry`. |
| `route.trigger` / `route.manage` | Trigger, pause, resume, or inspect routes and run history. |
| `event.ingest` | Submit external events via `/api/v1/ingest/events` (client companion tokens). |

### 3.3 Core Timer Service (`timers.py`)

Centralized async scheduler replacing ad-hoc plugin loops:
* Supports timezone-aware **cron** (`croniter`, UTC default), **interval**, and **one-shot** timers via `ctx.timers`.
* Defaults to `overlap_policy="skip"` to prevent concurrent pileups during slow network calls.
* Tracks `owner_id`, `state`, `next_run_at`, `last_run_at`, `last_error`, and `run_count`, and automatically cancels all timers owned by a plugin on stop or hot-reload.

### 3.4 Signed Async EventBus (`bus.py`) & Outbound Network Policy (`net.py`)

* **EventBus:** Bounded parallel subscriber dispatch (`app.bus_max_concurrency`, default `16`), per-handler timeout (`app.bus_handler_timeout_seconds`, default `30s`), wildcard topic matching (`*`), and per-subscriber fault isolation. When `app.require_signed_bus: true` (default), every `ScopedEventBus` stamps an ephemeral HKDF-derived HMAC-SHA256 `_sig` envelope with monotonic sequence numbers and ±60s replay protection.
* **Outbound SSRF Policy (`core/net.py`):** Every outbound HTTP request in Core, built-in HTTP plugins, remote RPC proxies, and AI providers goes through `validate_outbound_url` / `safe_request`:
  * Always blocks cloud metadata & link-local ranges (`169.254.0.0/16`, `fe80::/10`, non-HTTP(S) schemes).
  * Automatically blocks loopback/private RFC 1918/ULA networks in `auth_mode: remote` unless explicitly allowlisted under `app.network.allowed_hosts`.
  * Validates DNS-resolved IP addresses (including IPv4-mapped IPv6) and every redirect hop, stripping `Authorization`/`Cookie` headers across origins.

### 3.5 Route Scheduler, Pipeline & Outbox-First Delivery (`scheduler.py`, `pipeline.py`, `state.py`)

* **Scheduler:** Supports `event_driven` (with optional `debounce_seconds` quiet-window batching backed by SQLite `event_buffer`), `timed` (`poll` with `only_if_changed`, or `digest` draining buffered events), and `manual` triggers.
* **Outbox-First Single-Sender Pipeline (`Pipeline.send_claimed`):**
  * Executes `Filter -> Sequential Enrichers -> Formatter -> Durable Outbox Record -> Claim & Send`. All live route runs, retries, operator resends, and Studio destination tests flow through the same single sender (`Pipeline.send_claimed` / `Pipeline.deliver_single`)—no caller invokes `EventSink.send()` directly.
  * Buffered event consumption and outbox insertion commit atomically inside one SQLite transaction (`enqueue_outbound`), preventing duplicate batch consumption across concurrent ticks or hot-reloads.
  * **Monotonic Ordering & Coalescing:** Every outbox intent receives a strictly monotonic sequence number (`outbox_sequence.next_seq` → `delivery_outbox.seq`). Pending `update_or_create` deliveries for the same `(destination_id, update_key)` coalesce cleanly so the newest update always wins without older revisions clobbering newer ones.
  * **Durable Rate Limits & Idempotency:** Upstream `Retry-After` deadlines persist in `delivery_rate_limits` across restarts and coalesced updates. Accepted/superseded explicit idempotency keys persist compactly in `accepted_idempotency_keys` independent of finished-history pruning (with automatic one-time migration from legacy pre-v2.1 tables).
  * **Explicit Outcomes & `uncertain` Operator Reconciliation:** Sinks return a `DeliveryReceipt` carrying `disposition` (`accepted` | `retry_queued` | `dead_lettered` | `uncertain` | `unresolved`), `operation` (`create` | `edit`), and optional `retry_after_seconds`. Transient failures retry with exponential backoff (`pending` → `dead_letter`). Ambiguous post-send failures or stale leases on non-idempotent `create` operations transition to **`uncertain`** (never blindly reposted) until an admin reconciles them via Web Studio, `POST /api/v1/deliveries/{id}/reconcile`, or the approval-gated AI tool (`resend` or `mark_delivered`, optionally binding a verified `external_message_id` for future PATCH updates).

### 3.6 Plugin Registry, Multi-File Pack Loader & Distributed Runtimes (`interfaces.py`, `manifest.py`, `registry.py`, `rpc_host.py`, `remote_rpc.py`)

Every plugin declares a validated `PluginManifest` (`api_version: "1.0"`, SemVer, SPDX license, required/optional permissions, capabilities in `provides`, `DestinationFormatSpec`, optional `studio` metadata, and optional `skills`). Before activation, `BridgeApp` verifies cryptographic trust and manifest alignment.

For Bridge Packs shipping multi-file Python packages (`server/plugins/<pkg>/__init__.py:<Class>`), `load_plugin_classes_from_file` registers a singleton source-only import finder (`_PackSourceOnlyFinder` at `sys.meta_path[0]`) that resolves relative submodule imports strictly inside the pack root without writing `.pyc`/`__pycache__` bytecode (keeping Ed25519 pack tree digests pristine), rejects symlinks escaping the pack root, and evicts/unregisters module subtrees on reload or pack uninstall for clean live hot-reloading.

ED-Bridge supports **three plugin isolation modes** declaratively in `config.yaml`:

| Mode (`isolation`) | Transport & Security | Use Case |
| :--- | :--- | :--- |
| `in_process` *(default)* | Python `BridgePlugin` / `SimplePlugin` inside host process; Ed25519 or HMAC trust verified before `initialize()`. | Built-in & trusted Python plugins/packs. |
| `subprocess` | OS child process (`SubprocessPluginProxy` + `edbridge.sdk.rpc_worker`) with secret-scrubbed environment and HKDF+HMAC-signed NDJSON JSON-RPC 2.0 over stdio. | Untrusted Python or polyglot (Go/Rust/Node) plugins. |
| `remote` | Remote HTTP(S) microservice (`RemoteRpcPluginProxy` + `edbridge serve-plugin`) with `OutboundNetworkPolicy` SSRF guards and mutual **Standard Webhooks v1** HMAC-SHA256 signing (`webhook_secret` required in `strict` trust mode). | Horizontally scaled or separately hosted plugin services. |

### 3.7 Cryptographic Security, Auth & Multi-Tenant RBAC (`security.py`, `auth.py`, `config_manager.py`)

* **Code Signing & Trust (`security.py`):**
  * **RFC 8032 Ed25519 Publisher Signing:** Detached `plugin.sig.json` (single plugin) or `bridge-pack.sig.json` (whole pack tree digest) verified offline against admin-pinned public keys (`trusted_publishers` table, managed via `edbridge trust-key` or Web Studio Security panel).
  * **Local Trust Registry:** HKDF+HMAC-SHA256 pins (`trusted_plugins` table, `edbridge trust-plugin`).
  * **Live Hot-Reload Enforcement:** `BridgeApp.reload()` clears cached pack/plugin trust state, re-discovers and re-verifies packs against current trusted keys, and immediately activates newly pinned packs or drops revoked ones.
  * **Tampered sources are always blocked before `initialize()`/`register()` regardless of trust mode.**
* **Authentication & RBAC (`auth.py`):**
  * `auth_mode: local` (loopback single-operator convenience) vs `auth_mode: remote` (multi-user server requiring `scrypt`-hashed accounts, `HttpOnly; SameSite=Lax` sessions, same-origin CSRF checks, and `trusted_proxies` TLS enforcement for remote ingest).
  * Roles: `admin`, `operator`, `member` (with backward-compatible alias `commander`).
  * **Workspace / Campaign Scoping:** Granular per-workspace `CampaignPermission` grants (`campaign.view`, `campaign.manage`, `card.create/edit/delete/send`, `route.manage`, `data.poll`) and per-member `allowed_targets` / `allowed_destinations` filters enforced across HTTP Studio endpoints and AI Orchestrator tools.
* **Atomic Secret-Preserving Config (`config_manager.py`):**
  * Masks secrets with `••••••••` (`MASK_SENTINEL`) in API responses and AI tool outputs; validates changes before mutating `.env`; writes `config.yaml` atomically while preserving `${ENV_VAR}` placeholders; serialized by shared `BridgeApp.config_lock` across both Web Studio and AI Orchestrator.

### 3.8 CommonMark Markup & Safe Mail-Merge Templates (`markup.py`, `templates.py`)

* Portable **CommonMark** AST parsing via pure-Python `markdown-it-py` (aligned with `CommonMark.dtd`) rendered natively per destination (`discord`, `html`, `plain`, extensible for Slack/email).
* Declarative `ReportTemplate` expressions (`{{path | filter}}` with `number`, `percent`, `progress_bar`, `top_list`, `datetime`, `relative`, `upper`, `lower`, plus batch aggregates) evaluated safely with **zero `eval()`**.

---

## 4. Published Bridge Pack Format (v1.0) & Reference Pack

> Full specification: [docs/pack_format.md](pack_format.md) · JSON Schema Draft 2020-12: [schemas/bridge-pack-v1.0.json](../schemas/bridge-pack-v1.0.json)

A **Bridge Pack** (`bridge-pack.yaml`, `api_version: "1.0"`) is a published, JSON-Schema-validated, Ed25519-signable vertical-slice package unifying **server-side** and **data-side** resources:

* **Server-Side (`server/`):** Discrete `BridgePlugin` modules (`in_process`, `subprocess`, or `remote`), CSP-sandboxed Studio UI tabs (`server/studio/`), pluggable editors (`studio_editors`), and authorized AI `SKILL.md` playbooks (`server/skills/`).
* **Data-Side (`data/`):** Downloadable client companion plugins/agents (`data/companions/`), separate per-member provisioning config templates (`data/provisioning/`), external artifact & outbound API host descriptors (`data/artifacts`), and shared JSON Schema event payload contracts (`data/schemas/`).
* **Recipes (`recipes/`):** Starter templates and routes.
* **Domain Overrides (`overrides`):** Studio branding (`app_title`, `subtitle`, `accent_color`), UI vocabulary (`Workspace` → `Campaign`, `Member` → `Commander`, `Client` → `EDMC`), member profile schemas, and `assistant_context` for the AI orchestrator.

### Override Precedence (Deterministic)
`Core Neutral Defaults` < `Enabled Bridge Packs (ordered by priority, pack_id)` < `Instance Admin config.yaml (app.branding / app.vocabulary)`

### Pack Distribution & Security Properties
* **Dual Distribution:** Installable PEP 621 Python wheel (`[project.entry-points."edbridge.packs"]`) **or** language-agnostic portable `.ebpack` archive / folder dropped into `packs/`.
* **Clean `.ebpack` Extraction & Legacy Upgrade:** Archives extract into a validated staging directory (rejecting path traversal and symlinks) and atomically replace prior extractions—including legacy unpacked `packs/<pack_id>/` directories (rejecting symlinks, clearing stale `_PackSourceOnlyFinder` prefixes, and rolling back on failure)—so stale files never invalidate tree digests. Catalog-ID installs (`install_pack_by_id`), batch installs (`POST /api/v1/packs/install-batch`), and `edbridge update-packs` enforce `expected_pack_id` manifest matching to prevent catalog archive substitution.
* **Guided Pack Store Onboarding, Post-Install Quick Setup & Updates:** Pure Core launches with zero pre-installed domain packs (`EDBridge-win64.zip` ships empty `packs/` & `plugins/` directories). When an admin connects to an instance with 0 packs and `packs_onboarding_dismissed` unset, Web Studio renders `PackOnboardingView` to browse the signed catalog, opt into official key trust, batch-install packs, or skip to Core-only mode. Immediately after pack installation—and anytime from **Packs & Clients → Quick Setup**—`PostInstallSetupPanel` queries `GET /api/v1/setup/pack-context` and submits `POST /api/v1/setup/apply` to atomically save plugin `setup_contributions` secrets to `.env` (seeding `bootstrap_config()` for newly installed pack plugins), import selected starter recipes with automatic destination binding, and surface companion downloads + personal config generation. Installed packs and Core releases can be checked on demand via `check_all_updates()` / `check_pack_updates()` / `edbridge update-packs` or Web Studio **Check Updates**, or periodically via an **opt-in** background timer (`app.update_check_enabled`, default `false`, `core/updates.py`, SQLite-cached and reconciled live against installed versions) that surfaces sidebar badges in Web Studio under your SSRF network policy.
* **Immutable Companion Downloads + Separate Personal Config:** `GET /api/v1/packs/{pack_id}/companions/{companion_id}/download` builds a byte-for-byte deterministic ZIP (sorted entries, fixed timestamps) with `X-EDBridge-Companion-SHA256` and `X-EDBridge-Pack-SHA256` headers. Per-member tokens/URLs are generated separately via `POST .../config`, keeping client binaries verifiable.
* **CSP-Sandboxed Studio Tabs (`edbridge.tab.*`):** Served with `Content-Security-Policy: sandbox allow-scripts; connect-src 'none'; frame-ancestors 'self';` (opaque `null` origin) and bridged through `SandboxedPluginTab.tsx`, which blocks sensitive paths (`/api/v1/auth/`, `/api/v1/users`, `/api/v1/security`, `/api/v1/config`, `/api/v1/ai`).

### Official Reference Packs
* **Elite Dangerous Pack (`packages/edbridge-elite/`, `edbridge-elite` v0.3.0+ — 100% Self-Contained):**
  * **Server Plugins (`server/plugins/`):** All four Elite plugins travel inside the pack (`elite_dangerous` — EDMC ingest, local journal tailer with rollover checkpoints, session state, weekly/BGS tick tracker; `raven_colonial` — batch `/api/project/poll` poller, context enricher, formatters, opt-in `raven_colonial.recorder` mutation sink; `inara`; and `edsm`) using relative imports and loaded zero-`.pyc` directly from the `.ebpack` archive.
  * **Sandboxed Studio Tab:** `server/studio/builds/index.html` (live Colonization Builds & Market Finder).
  * **Client Companion:** `data/companions/edmc/` (bundled **EDMC 5.8.0+ plugin** `EDBridge` with `sqlite3` offline spool, worker thread, `timeout_session`, Auto-record / Auto-post toggles, and separate `edbridge_config.json` provisioning template).
  * **AI Skills:** `server/skills/colonization-ops/SKILL.md` and `server/skills/edmc-setup/SKILL.md`.
  * **Domain Overrides:** Branding (`ED-Bridge`), vocabulary (`Campaigns`, `Commanders`, `CMDR Name`, `EDMC`), and `assistant_context`.
* **DevOps & Service Ops Reference Pack (`packages/edbridge-devops/`, `edbridge-devops`):**
  * Proves domain-agnostic Core portability with `edbridge run --core-only` (`get_core_plugins()`): bundles `DevOpsMonitorPlugin` (HTTP `/healthz` poller, CI/CD release relay ingestor, incident card formatter with interactive Action Row buttons), `OpsBridge` (`Service` / `Engineer`) overrides, sandboxed `Service Health` tab, `incident-triage` AI skill, zero-dependency `OpsBridgeCIRelay.zip` companion, and `service_health_monitor` starter recipe.
* **Matrix Room Connector Pack (`packages/edbridge-matrix/`, `edbridge-matrix` v0.1.0+):**
  * Standalone, zero-extra-dependency destination-sink Bridge Pack providing `matrix.room` without expanding Pure Core or overriding Studio branding/vocabulary. Speaks the open Matrix Client-Server API (`PUT /_matrix/client/v3/rooms/{roomId}/send/m.room.message/{txnId}`) with `Authorization: Bearer` headers, XSS-safe `org.matrix.custom.html` + plain-text fallback, **in-place live edits via `m.replace`** (`post_mode: update_or_create` + `update_key`), `429 M_LIMIT_EXCEEDED` `retry_after_ms` backoff, stale `404`/`M_NOT_FOUND` recovery, and `/_matrix/client/versions` + `/whoami` format probing. Published as signed `edbridge-matrix.ebpack` in GitHub Releases and `pack-index.json`.

---

## 5. Isolated AI Assistant, Orchestrator & Skills Library (`src/edbridge/ai/`)

> Full guide: [docs/ai_orchestrator.md](ai_orchestrator.md)

The AI subsystem lives in its own isolated package (`src/edbridge/ai/`) outside `core/`, is **disabled by default** (`ai.enabled: false`), and uses zero external LLM SDK dependencies (speaking native HTTP JSON protocols through `aiohttp` + `core/net.py`).

### 5.1 Pluggable Local & Account-Based Providers (`ai/providers.py`)
* **Local / Self-Hosted:** `ollama` (`/api/chat`, `/api/tags`) and `openai_compatible` (LM Studio, llama.cpp, vLLM, LocalAI, OpenRouter, Groq, DeepSeek).
* **Account-Based Cloud:** `gemini` (`x-goog-api-key`), `openai` (Bearer), `anthropic` (`x-api-key`).
* Enforces `OutboundNetworkPolicy` SSRF rules (allowing localhost/LAN for local providers only in `auth_mode: local` when `allow_local_endpoint: true`) and sanitizes `extra_headers` against CRLF injection.

### 5.2 Operating Modes, Campaign-Scoped RBAC & Proposals (`ai/orchestrator.py`)
* **Modes:** `disabled`, `assistant` (read-only diagnostics & drafts), `orchestrator_confirm` (read-only auto + mutating actions queued as `ActionProposal`s for one-click approval), and `orchestrator_auto` (immediate execution of `ai.allowed_actions`).
* **Multi-Tenant Security Guardrails:**
  * All configuration reads pass through `mask_secrets()`.
  * Read and write tools (`inspect_configuration`, `list_run_history`, `list_deliveries`, `trigger_route`, `pause_route`, `resume_route`, `retry_delivery`, `list_proposals`, `approve_proposal`, `reject_proposal`) enforce both global role (`member`/`operator`/`admin`) and per-workspace campaign membership for non-admin users.
  * Stale pending proposals cannot be approved if AI is later disabled or switched to read-only `assistant` mode.
  * `save_template` / `save_route` acquire `BridgeApp.config_lock` to serialize writes with Web Studio.

### 5.3 Internal & Authorized Plugin Skills Library (`ai/skills.py`, `ai/builtin_skills/`)
* Uses standard **`SKILL.md`** documents (YAML frontmatter + Markdown playbooks).
* **Internal Core Skills:** `diagnostics`, `route-authoring`, `report-templates`, `pack-onboarding` — domain-agnostic, always loaded, and immutable against external shadowing.
* **Authorized External Skills:** Plugins (`PluginManifest.skills`) and Bridge Packs (`bridge-pack.yaml` → `server.skills`) contribute namespaced skills (`<source_id>:<skill_id>`).
* **Cryptographic Trust Gate (`ai.skill_trust_mode`):**
  * `verified` *(default)*: Only internal built-ins, installed entry-point packs/plugins, or cryptographically verified (`publisher_signed` Ed25519 / `signed` local HMAC) sources may register skills. Blocked attempts are recorded in an admin audit list.
  * `all_enabled`: Allows non-tampered enabled local sources for development. **Tampered sources are always blocked.**
* **Progressive Prompt Loading:** Injects a compact Skill Index + up to `ai.max_auto_skills` matched playbooks per prompt, and exposes `list_skills` / `read_skill(skill_id)` tools so small local models stay well within context limits.

---

## 6. Access Interfaces Layer (`src/edbridge/interfaces/`, `web/`)

All control surfaces sit strictly above `BridgeApp`:

### 6.1 CLI Interface (`interfaces/cli/` — `edbridge`)
Split into `main.py` (root Click group + daemon/runtime commands), `common.py`, `plugins_cmd.py`, `packs_cmd.py`, and `ops_cmd.py`:
* **Runtime & Operations:** `run` (supports `--core-only`), `status`, `timers`, `history`, `trigger`, `validate`, `check`, `plugins`, `export-schema`, `backup`, `restore`, `diagnostics`.
* **Plugin Lifecycle & Signing:** `new-plugin`, `verify-plugin`, `keygen`, `sign-plugin`, `trust-key`, `trust-plugin`, `serve-plugin`.
* **Bridge Packs:** `new-pack`, `verify-pack`, `sign-pack`, `build-pack`, `install-pack` (accepts catalog `pack_id`, HTTPS URL, or local `.ebpack`, plus `--trust-official-key` / `--catalog-url`), `update-packs` (`--check`, `--pack`, `--catalog-url`), `rollback-pack`, `apply-recipe`, `packs`.
* **AI Orchestrator:** `ai status`, `ai check`, `ai models`, `ai skills`, `ai ask`.

### 6.2 HTTP Control, Studio & Ingest API (`interfaces/http/`)
Served via `aiohttp.web` (`127.0.0.1:8765` by default):
* **Control & Observability:** `/api/v1/health`, `/api/v1/status`, `/api/v1/routes` (+ `trigger`/`pause`/`resume`), `/api/v1/targets` (+ `poll`), `/api/v1/timers` (+ `fire`), `/api/v1/history`, `/api/v1/deliveries` (+ `retry`, `reconcile` with optional `external_message_id`, `dismiss`), `/api/v1/schemas/*.json`.
* **Ingest (CloudEvents 1.0 & Standard Webhooks):** `/api/v1/ingest/ping`, `POST /api/v1/ingest/handshake`, `POST /api/v1/ingest/events` (legacy batch, CloudEvents Structured/Batch/Binary, ED-Bridge HMAC or Standard Webhooks `v1,` signatures, TLS enforcement in remote mode).
* **Studio & Admin:** Auth/setup (`/api/v1/auth/*`), users & workspace memberships (`/api/v1/users/*`), config & plugins CRUD (`/api/v1/config/*`, `/api/v1/plugins/*`), Discord Bot settings & command registration (`GET/PUT /api/v1/interfaces/discord-app`, `POST /api/v1/interfaces/discord-app/register-commands`), security & trusted keys (`/api/v1/security/*`), templates & live previews (`/api/v1/templates/*`), API target analyzer (`/api/v1/analyze-target`).
* **Bridge Packs, Onboarding, Post-Install Setup, Catalogs & Updates:** `GET /api/v1/packs`, `POST /api/v1/packs/inspect`, `POST /api/v1/packs/install`, `POST /api/v1/packs/catalog` (annotated with `update_available`), `POST /api/v1/packs/inspect-url`, `POST /api/v1/packs/install-url`, `POST /api/v1/packs/install-batch`, `POST /api/v1/packs/check-updates`, `GET /api/v1/updates/status`, `POST /api/v1/updates/check`, `POST /api/v1/packs/onboarding/dismiss`, `DELETE /api/v1/packs/{pack_id}`, `GET /api/v1/packs/{pack_id}/recipes/{recipe_id}`, `POST /api/v1/packs/{pack_id}/recipes/{recipe_id}/apply`, `GET /api/v1/setup/pack-context`, `POST /api/v1/setup/apply`, `GET /api/v1/packs/{id}/studio-assets/{path}`, `GET /api/v1/packs/{id}/companions/{cid}/download`, `POST /api/v1/packs/{id}/companions/{cid}/config`.
* **AI & Skills:** `/api/v1/ai/status`, `PUT /api/v1/ai/config`, `POST /api/v1/ai/check`, `POST /api/v1/ai/models`, `POST /api/v1/ai/chat`, `/api/v1/ai/proposals` (+ `approve`/`reject`), `/api/v1/ai/skills` (+ `GET`/`PUT /api/v1/ai/skills/{skill_id}`).
* **Discord Interactions Webhook:** `POST /discord/interactions` (Ed25519-verified via `X-Signature-Ed25519` + `X-Signature-Timestamp`, active when `interfaces.discord_app.enabled: true`).

### 6.3 Browser-First Web Studio (`web/` → `interfaces/http/static/`)
Built with **React + Vite + TypeScript** and compiled into static assets bundled in the Python package and Windows executable (with a zero-build fallback UI in `interfaces/http/ui.py`):
* **Dynamic Vocabulary & Branding (`web/src/vocabulary.tsx`):** Adapts labels/branding dynamically from active Bridge Packs and admin overrides.
* **Pluggable Report Builder Editors (`web/src/editors/`):** Unified `EditorRegistry` with lazy-loaded **Visual (TipTap)** ProseMirror editor (atomic `{{field}}` pills), **Visual (Lite)**, **Markdown**, and CSP-sandboxed plugin editors (`StudioEditorSpec`, `edbridge.editor.*` JSON-RPC 2.0).
* **Studio Panels:** Guided First-Run Pack Store Onboarding (`PackOnboardingView.tsx`), Reusable Post-Install Guided Quick Setup (`PostInstallSetupPanel.tsx`), Dashboard & Live Overview, Dedicated Deliveries & History Observability View (`DeliveriesView.tsx`, with SSE live updates, non-retryable badges, and uncertain reconciliation), Report & Post Builder (`ReportBuilderView.tsx` + `components/report_builder/*`, with destination-aware `DestinationFormatSpec` limit gauges and live platform previews), Routes & Schedules, Sandboxed Pack Tabs (`SandboxedPluginTab.tsx`), Bridge Packs Manager (`PacksPanel.tsx` + `components/packs/*`), AI Assistant & Proposal Approval (`AssistantView.tsx`), AI Model & Skills Library Manager (`AiSettingsPanel.tsx`), and Configuration (Data Sources, Destinations, Workspaces, Security/Trusted Keys, Network SSRF Policy, Users/RBAC).

### 6.4 Discord App Interface (`interfaces/discord_app/`)
Enabled declaratively under `interfaces.discord_app`:
* **Two Transport Modes:** Outbound Discord Gateway v10 WebSocket (`mode: gateway`, zero inbound ports, `intents: 0`) **or** Ed25519-verified HTTP Interactions (`mode: http` at `POST /discord/interactions`).
* **Slash Commands & Interactive Buttons:** Registers `/edbridge status|routes|trigger|timers` automatically on startup (global or per-guild) and handles `MESSAGE_COMPONENT` button clicks (`edb:trigger:<route_id>`, `edb:timer:<timer_id>`) emitted by the `discord.app` sink.
* **Role-Based RBAC:** Maps Discord role IDs to allowed routes (`role_routes`) and full operator controls (`admin_role_ids`), fail-closed by default.

---

## 7. Built-In Core Plugins (`src/edbridge/plugins/`)

`src/edbridge/plugins/` is 100% domain-neutral (`get_core_plugins()` and `get_builtin_plugins()` return only the eight universal Core connectors). All domain-specific and optional self-hosted chat plugins live inside independently installable Bridge Packs (`packages/edbridge-elite/`, `packages/edbridge-devops/`, `packages/edbridge-matrix/`, or runtime-installed `.ebpack` archives in `packs/`):

| Plugin | Scope | Capabilities |
| :--- | :--- | :--- |
| `discord` | Core (`src/edbridge/plugins/`) | `discord.webhook` sink + `discord.app` Bot sink (`POST`/`PATCH` live-updating embeds, interactive Action Row buttons, rate-limit backoff) |
| `email_smtp` | Core (`src/edbridge/plugins/`) | SMTP email sink (HTML + plaintext rendered from CommonMark) |
| `generic_webhook` | Core (`src/edbridge/plugins/`) | Configurable HTTP JSON webhook sink |
| `gotify` | Core (`src/edbridge/plugins/`) | Gotify self-hosted / localhost push notification sink (`gotify.push`) |
| `http_json` | Core (`src/edbridge/plugins/`) | Generic JSON HTTP API poller & enricher |
| `ntfy` | Core (`src/edbridge/plugins/`) | ntfy.sh / self-hosted push notification sink |
| `slack` | Core (`src/edbridge/plugins/`) | Slack Incoming Webhook (Block Kit + plain-text fallback) sink (`slack.webhook`) |
| `twilio_sms` | Core (`src/edbridge/plugins/`) | Twilio SMS sink |
| `matrix_sink` | Pack (`edbridge-matrix` v0.1.0+) | Matrix room sink (`matrix.room`) with safe HTML cards and `m.replace` in-place live edits |
| `elite_dangerous` | Pack (`edbridge-elite` v0.3.0+) | EDMC ingestor, local journal tailer + checkpoints, session tracker, weekly/BGS ticks |
| `raven_colonial` | Pack (`edbridge-elite` v0.3.0+) | Batch `/api/project/poll` poller, context enricher, formatters, opt-in `raven_colonial.recorder` mutation sink |
| `inara` / `edsm` | Pack (`edbridge-elite` v0.3.0+) | Community API pollers/enrichers |

---

## 8. Key Sequence Flows

### Flow A: Event-Driven Delivery with Debounce & Outbox-First Single Sender
```mermaid
sequenceDiagram
    participant C as Client Companion (e.g. EDMC)
    participant H as HTTP Ingest API
    participant B as Signed EventBus
    participant S as Route Scheduler
    participant P as Pipeline (Single Sender)
    participant O as Delivery Outbox (SQLite)
    participant D as EventSink (e.g. Discord)

    C->>H: POST /api/v1/ingest/events (Standard Webhooks / CloudEvents)
    H->>B: Publish signed InternalEvent
    B->>S: Route matches (event_driven, debounce=15s)
    S->>S: Buffer event & reset Core oneshot timer
    Note over S: Quiet window elapses
    S->>P: Filter -> Enrich -> Format (CommonMark -> OutboundMessage)
    P->>O: Atomically consume buffer + enqueue outbox row (monotonic seq / coalesce)
    P->>O: Claim leased delivery row
    P->>D: Send message (POST / PATCH)
    alt Accepted (2xx)
        D-->>P: DeliveryReceipt (disposition=accepted)
        P->>O: Mark delivered & persist idempotency / message ID
    else Transient / Rate Limit (429 / 5xx)
        D-->>P: DeliveryReceipt (retry_after_seconds)
        P->>O: Persist retry deadline & delivery_rate_limits
    else Ambiguous Post-Send Failure
        D-->>P: DeliveryReceipt (disposition=uncertain)
        P->>O: Mark uncertain (awaits admin reconcile: resend | mark_delivered)
    end
```

### Flow B: AI Orchestrator Confirm-Mode Turn
```mermaid
sequenceDiagram
    participant U as Operator (Web Studio / CLI)
    participant A as AiOrchestrator (src/edbridge/ai/)
    participant SK as Skills Library
    participant M as Local or Account AI Model
    participant F as BridgeApp Facade

    U->>A: Prompt ("Check failed deliveries and retry the dead-letter one")
    A->>SK: Render Skill Index + match top SKILL.md playbooks
    A->>M: System prompt + RBAC-filtered tools + user prompt
    M-->>A: ToolCall: list_deliveries(status="dead_letter")
    A->>F: Read campaign-scoped outbox rows
    F-->>A: Masked/scoped delivery list
    A->>M: Tool result
    M-->>A: ToolCall: retry_delivery(delivery_id="del_123")
    A->>A: Queue Pending Proposal (mode=orchestrator_confirm)
    A-->>U: Summary + Pending Proposal card [Approve / Reject]
    U->>A: Approve proposal (re-checks active mode, role & workspace scope)
    A->>F: retry_delivery_now("del_123")
    F-->>U: Execution result
```

---

## 9. Project Layout

```text
EDBridge/
├── pyproject.toml                   # Core PEP 621 package (includes static UI + builtin_skills)
├── config.example.yaml              # Starter configuration template
├── .env.example                     # Secret placeholder template
├── Dockerfile / docker-compose.yml  # Remote / multi-user container deployment
├── docker-compose.dev.yml           # Localhost-only Matrix Conduit + Gotify dev stack
├── schemas/
│   ├── bridge-pack-v1.0.json        # Published JSON Schema Draft 2020-12 for Bridge Packs
│   └── pack-index-v1.0.json         # Published JSON Schema Draft 2020-12 for Pack Catalogs
├── docs/
│   ├── images/                      # Web Studio desktop screenshots (Dashboard, Editor, Packs, Discord Bot)
│   ├── user_guide.md                # End-user guide (installation, plugins/packs, report editor, backup)
│   ├── architecture.md              # This specification (v3.5)
│   ├── local_dev_stack.md           # Local Conduit (Matrix) + Gotify Docker Compose quickstart
│   ├── pack_format.md               # Bridge Pack v1.0 developer specification
│   ├── plugin_sdk.md                # Public Plugin SDK (edbridge.sdk v1.0) guide
│   └── ai_orchestrator.md           # Optional AI Assistant, Orchestrator & Skills guide
├── src/edbridge/
│   ├── launcher.py                  # Standalone Windows/frozen launcher
│   ├── core/                        # Domain-agnostic Core Engine (modularized)
│   │   ├── app.py / app_packs.py / app_updates.py / app_plugins.py / app_deliveries.py
│   │   ├── auth.py                  # scrypt auth, sessions, roles, campaign RBAC
│   │   ├── backup.py                # WAL-safe SQLite backup/restore & secret-scrubbed diagnostics bundle
│   │   ├── bus.py                   # Signed async EventBus (bounded concurrency)
│   │   ├── config.py / config_manager.py
│   │   ├── events.py / schema.py    # InternalEvent, CloudEvents, Core Traits, OutboundMessage
│   │   ├── interfaces.py / manifest.py / registry.py
│   │   ├── markup.py / templates.py # CommonMark AST + safe {{expr | filter}} templates
│   │   ├── net.py                   # Mode-aware SSRF & redirect protection
│   │   ├── packs.py / pack_catalog.py # Bridge Pack v1.0 loader, Ed25519 signing, remote catalogs, companions
│   │   ├── permissions.py           # PermissionGuard & scoped contexts
│   │   ├── pipeline.py / pipeline_helpers.py / pipeline_simulator.py
│   │   ├── state.py / state_auth.py / state_outbox.py
│   │   ├── scheduler.py / timers.py / targets.py
│   │   ├── rpc_host.py / remote_rpc.py # Subprocess & Remote HTTP JSON-RPC 2.0 proxies
│   │   ├── security.py              # Ed25519, HKDF, HMAC, Standard Webhooks v1
│   │   ├── stream.py                # Bounded SSE StreamHub for live Web Studio updates
│   │   ├── updates.py               # Opt-in Core release & Pack catalog update checker
│   │   ├── extensions.py / api_analyzer.py
│   ├── ai/                          # Isolated optional AI subsystem
│   │   ├── providers.py             # Ollama, OpenAI-compatible, Gemini, OpenAI, Anthropic
│   │   ├── orchestrator.py          # RBAC tool loop, campaign scoping, Pending Proposals
│   │   ├── skills.py                # SkillRegistry, SKILL.md parser, trust gate
│   │   └── builtin_skills/          # Internal domain-agnostic Core SKILL.md playbooks
│   ├── sdk/                         # Public Plugin SDK (SimplePlugin, testing, rpc_worker, remote_server)
│   ├── interfaces/
│   │   ├── cli/                     # Click CLI (main, common, plugins_cmd, packs_cmd, ops_cmd)
│   │   ├── discord_app/             # Discord App Bot Gateway WS, Ed25519 HTTP interactions, role RBAC
│   │   └── http/                    # aiohttp REST/Studio/Ingest API (server + 11 domain route modules) + bundled React static UI
│   └── plugins/                     # Pure Core universal connectors ONLY (8: Discord, Gotify, ntfy, Slack, Twilio, SMTP, Webhook, HTTP JSON)
├── packages/
│   ├── edbridge-elite/              # Official self-contained Elite Dangerous Bridge Pack v1.0 (0.3.0+)
│   │   ├── pyproject.toml           # Exposes [project.entry-points."edbridge.packs"]
│   │   └── src/edbridge_elite/pack/ # bridge-pack.yaml, server/plugins (4 ED plugins), server/studio, server/skills, data/companions, recipes
│   ├── edbridge-devops/             # Reference non-gaming DevOps & Service Ops Bridge Pack v1.0
│   │   ├── pyproject.toml           # Exposes [project.entry-points."edbridge.packs"]
│   │   └── src/edbridge_devops/pack/# DevOpsMonitorPlugin, OpsBridge overrides, Service Health tab, incident-triage skill, CI relay
│   └── edbridge-matrix/             # Standalone Matrix Room Connector Bridge Pack v1.0 (0.1.0+)
│       ├── pyproject.toml           # Exposes [project.entry-points."edbridge.packs"]
│       └── src/edbridge_matrix/pack/# MatrixPlugin + MatrixRoomSink (matrix.room, safe HTML + m.replace live edits)
├── edmc_plugin/EDBridge/            # Standalone EDMC 5.8.0+ companion plugin source
├── web/                             # React + Vite + TypeScript Web Studio (modular views + components/report_builder + components/packs)
├── scripts/                         # build_windows.py, build_release_assets.py, dev_bootstrap_local.py, package_edmc.py, smoke_packaging.py
└── tests/                           # Pytest suite (core, isolation, packs, AI, SDK, RPC, HTTP, plugins)
```

---

## 10. Implementation Status & Roadmap

| Milestone | Scope | Status |
| :--- | :--- | :--- |
| **Core Engine & Interfaces (v1.0)** | EventBus, TimerService, Pipeline, Scheduler, SQLite state, CLI, HTTP API, ED/RC/Discord plugins, EDMC companion. | **Complete** |
| **Web Studio, Mail-Merge & Zero-Venv (v1.1)** | React Web Studio, Core Traits, CommonMark & safe templates, `scrypt` RBAC, Windows PyInstaller & Docker builds. | **Complete** |
| **Security, Delivery Outbox & Pluggable Editors** | Ed25519 + HKDF/HMAC signing, SSRF `core/net.py`, CloudEvents 1.0, Standard Webhooks v1, durable retry/dead-letter outbox, `StudioEditorSpec` + TipTap. | **Complete** |
| **Distributed Plugin Runtimes** | `SubprocessPluginProxy` (stdio HMAC JSON-RPC 2.0) and `RemoteRpcPluginProxy` + `edbridge serve-plugin` (HTTP Standard Webhooks JSON-RPC 2.0). | **Complete** |
| **Bridge Pack Format v1.0 & Domain Decoupling** | Published JSON Schema (`schemas/bridge-pack-v1.0.json`), `core/packs.py`, immutable companion downloads, CSP-sandboxed tabs, `packages/edbridge-elite/`, neutral Core & Studio vocabulary. | **Complete** |
| **Isolated AI Orchestrator & Skills Library** | `src/edbridge/ai/` (local & account model adapters, RBAC + campaign-scoped tool loop, Pending Proposals, internal + authorized plugin/pack `SKILL.md` library). | **Complete** |
| **One-Click Pack Manager & Recipes (v2.1)** | `.ebpack` upload/inspect/install, uninstall, and starter recipe preview/import across Core, HTTP API, CLI (`install-pack`, `apply-recipe`), and Web Studio UI. | **Complete** |
| **Discord App Sink & Bot Interface (v2.1)** | `discord.app` bot-token sink (`OutboundMessage.actions` interactive Action Row buttons) + `interfaces/discord_app/` (Gateway WebSocket & Ed25519 HTTP `/discord/interactions`, slash commands, role RBAC). | **Complete** |
| **Core/Pack Split & DevOps Reference Pack** | `get_core_plugins()` / `edbridge run --core-only`, `edbridge[elite]` extra, and non-gaming `packages/edbridge-devops/` reference pack. | **Complete** |
| **Signed Community Pack Catalog (v2.1)** | Remote/local Ed25519-signed Bridge Pack catalog index (`core/pack_catalog.py`, `app.pack_catalog_urls`), catalog browse/install in Web Studio & CLI (`install-pack <url>`). | **Complete** |
| **Outbox-First Delivery & Reconciliation (v2.1)** | Single-sender SQLite outbox (`Pipeline.send_claimed`), monotonic `seq` coalescing, durable `delivery_rate_limits`, `accepted_idempotency_keys`, and admin `uncertain` reconciliation (REST, Web Studio, AI Orchestrator). | **Complete** |
| **Operations, Official Catalog & Opt-In Trust (v2.2.0)** | Default official `pack_catalog_urls` + air-gapped opt-out, zero-implicit-trust one-click official key pinning (`edbridge trust-key --official` / Studio), WAL-safe SQLite backup/restore (`core/backup.py`), and secret-scrubbed diagnostics bundles. | **Complete** |
| **Pure Core Launcher, Self-Contained Packs & Guided Pack Store (v3.0.0)** | Domain-free Core (`src/edbridge/plugins/`), 100% self-contained `edbridge-elite.ebpack` (v0.3.0) with multi-file zero-`.pyc` pack loader, Pure Core `EDBridge-win64.zip`, guided first-run Pack Store onboarding, catalog install-by-ID, and `update-packs` / Web Studio update checks. | **Complete** |
| **Post-Install Quick Setup, Multi-Arch GHCR & Opt-In Update Badge (v3.1.0)** | Domain-agnostic post-install Guided Quick Setup (`PostInstallSetupPanel.tsx`, `/api/v1/setup/*`), `edbridge-devops` v0.2.0 setup contributions, Pure Core `Dockerfile` + multi-arch `linux/amd64`/`linux/arm64` GHCR publishing (`ghcr.io/10-bones/edbridge`) with live CI Docker smoke test, and opt-in background Core + Pack update checks (`core/updates.py`, `/api/v1/updates/*`) with Studio sidebar badges. | **Complete** |
| **Pack Compatibility, 1-Click Rollback, Live SSE & Code-Splitting (v3.2.0)** | `min_core_version` compatibility checks across inspect/install/catalog/updates, atomic directory pack rollback snapshots (`packs/.rollback/`, `POST /api/v1/packs/{id}/rollback`, `edbridge rollback-pack`), authenticated SSE live stream (`core/stream.py`, `GET /api/v1/stream`) with RBAC payload redaction + live Dashboard/Event Inspector updates, `React.lazy` Studio view splitting (zero >500 kB Vite chunks), and gated PyPI Trusted Publishing (OIDC) workflow. | **Complete** |
| **Deliveries View, Slack & Gotify Connectors, Perf & Modularization (v3.4.0–v3.4.1)** | Dedicated `DeliveriesView.tsx` + RBAC-filtered `/api/v1/deliveries` & `/api/v1/history`, Slack Incoming Webhook (`slack.webhook`) and Gotify (`gotify.push`) Core connectors, `O(N²)` `events_json` fan-out elimination (19.7× faster batch scheduling), `$BUILDPLATFORM` multi-arch Docker builds, and `studio_routes.py` split into 11 modules (`-84%`). | **Complete** |
| **Standalone Matrix Pack, Full Modularization & Local Dev Stack (v3.5.0+)** | Standalone `edbridge-matrix` Bridge Pack (`matrix.room` with safe HTML + `m.replace` live edits, signed `edbridge-matrix.ebpack` in releases & catalog), modularized `state.py` (`-59%`), `app.py` (`-68%`), `pipeline.py` (`-52%`), `cli/main.py` (`-87%`), `ReportBuilderView.tsx` (`-36%`), and `PacksPanel.tsx` (`-39%`), plus loopback-only `docker-compose.dev.yml` (Conduit + Gotify) and `scripts/dev_bootstrap_local.py`. | **Complete** |
