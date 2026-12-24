# ED-Bridge Public Plugin SDK (`edbridge.sdk`)

**Interface API Version:** `1.0` (`PLUGIN_API_VERSION = "1.0"`)  
**License:** MIT

Every ED-Bridge plugin — built-in or open-source third-party — **must** implement the published `BridgePlugin` interface and register strictly typed capabilities via `edbridge.sdk`. For rapid authoring, **`SimplePlugin`** wraps decorated methods into the exact same strict ABCs and auto-generates your `PluginManifest` so you can write a verified plugin in ~20 lines.

---

## 1. Open-Source Standards Adopted

| Area | Open Standard | How ED-Bridge Uses It |
|---|---|---|
| **Packaging & Discovery** | **PEP 621** (`pyproject.toml`) + **PyPA Entry Points** (`importlib.metadata`) | Installable wheels declare `[project.entry-points."edbridge.plugins"]`; drop-in `plugins/<slug>/plugin.py` folders also work on frozen binaries. |
| **Static Typing** | **PEP 561** (`py.typed`) | Full type annotations exported from `edbridge.sdk` for `mypy` and `pyright`. |
| **Versioning & Licensing** | **SemVer 2.0.0** + **SPDX** License IDs | Validated on `manifest.version`, `manifest.min_core_version`, and `manifest.license`. |
| **Schemas** | **JSON Schema Draft 2020-12** | All `config_schemas()` plus published contracts (`edbridge export-schema --kind manifest\|event\|message\|pack\|pack-index` and `/api/v1/schemas/*.json`). |
| **Event Envelopes & HTTP Binding** | **CNCF CloudEvents 1.0** | `InternalEvent.to_cloudevent()` / `from_cloudevent()` plus native HTTP Structured (`application/cloudevents+json`), Batch (`application/cloudevents-batch+json`), and Binary (`ce-*` headers) ingress. |
| **Publisher Code Signing** | **RFC 8032 (Ed25519)** + PKCS#8/SPKI PEM | Detached `plugin.sig.json` release signatures verified against pinned publisher public keys (`edbridge keygen`, `sign-plugin`, `trust-key`). |
| **Key Derivation & Signal Auth** | **RFC 5869 (HKDF-SHA256)** + **RFC 2104 (HMAC-SHA256)** + **Standard Webhooks v1** | Domain-separated local trust pins, per-session EventBus MACs, and signed HTTP ingest supporting both `X-EDBridge-*` and `webhook-id` / `webhook-timestamp` / `webhook-signature` headers. |
| **Process Isolation (Optional)** | **JSON-RPC 2.0 over stdio** (LSP / MCP / go-plugin pattern) | `SubprocessPluginProxy` + `edbridge.sdk.rpc_worker` run untrusted or polyglot plugins in a secret-scrubbed OS process with HMAC-authenticated frames. |

---

## 2. 60-Second Quickstart (`edbridge new-plugin` + `SimplePlugin`)

Scaffold a compliant drop-in + PEP 621 plugin in one command:

```bash
edbridge new-plugin weather_alerts --kind source
edbridge verify-plugin plugins/weather_alerts/plugin.py --strict
edbridge trust-plugin plugins/weather_alerts/plugin.py
```

Or write one directly by subclassing **`SimplePlugin`** and decorating methods with `@poller`, `@sink`, `@enricher`, `@ingestor`, or `@formatter`:

```python
"""Minimal community plugin using SimplePlugin (~20 lines)."""

from __future__ import annotations

from typing import Any

from edbridge.sdk import (
    DeliveryReceipt,
    DestinationCategory,
    DestinationFormatSpec,
    InternalEvent,
    OutboundMessage,
    Permission,
    SimplePlugin,
    Target,
    enricher,
    poller,
    sink,
)


class WeatherAlertsPlugin(SimplePlugin):
    plugin_id = "weather_alerts"
    name = "Weather Alerts"
    version = "0.1.0"
    description = "Polls weather feeds and forwards alerts."
    author = "Community"
    license = "MIT"
    tags = ("weather", "alerts")
    default_permissions = (Permission.EVENT_PUBLISH, Permission.STATE_READ)

    @poller("weather_alerts.feed", schema={"type": "object", "properties": {"city": {"type": "string"}}})
    async def fetch(self, target: Target) -> list[InternalEvent]:
        return [
            InternalEvent(
                event_type="weather_alerts.reading",
                source_id=self.plugin_id,
                target_id=target.target_id,
                data={"city": target.settings.get("city", "Sol"), "temp_c": 21},
            )
        ]

    @enricher("weather_alerts.units")
    async def add_units(self, event: InternalEvent) -> dict[str, Any]:
        return {"temp_f": round(float(event.data.get("temp_c", 0)) * 9 / 5 + 32, 1)}

    @sink(
        "weather_alerts.webhook",
        category=DestinationCategory.AUTOMATION,
        format_spec=DestinationFormatSpec(
            display_name="Weather Alerts Webhook",
            markup="commonmark",
            preview_style="plain",
            max_title_chars=256,
            max_body_chars=4000,
            max_total_chars=4096,
            recommended_body_chars=1000,
            max_fields=10,
            notes="Declare your destination format limits so the Report Builder can size posts.",
        ),
    )
    async def send(
        self, message: OutboundMessage, destination_id: str, settings: dict[str, Any]
    ) -> DeliveryReceipt:
        return DeliveryReceipt(destination_id=destination_id, success=True)
```

`SimplePlugin` automatically:
- Builds a validated `PluginManifest` with matching `PluginProvides` (zero duplicate declarations).
- Wraps each decorated method into a real `TargetPoller` / `EventSink` / `ContextProvider` / `EventIngestor` / `MessageFormatter` ABC subclass that passes strict `isinstance` enforcement.
- Aggregates JSON Schema Draft 2020-12 configuration schemas from your decorators.

For full low-level control (custom `EventSource` daemons, `MutationSink`, `EventFilter`, custom `TypeDescriptor`s, or lifecycle hooks), subclass `BridgePlugin` directly as shown in Section 4.

---

## 3. Connection & Registry Security (Signed Registry + Ephemeral Session Keys)

ED-Bridge enforces two independent layers of cryptographic protection combining Python standard-library primitives (HKDF-SHA256, HMAC-SHA256, SHA-256) with RFC 8032 Ed25519 publisher signatures (`cryptography`):

### A. Asymmetric Publisher Code Signing (RFC 8032 Ed25519) & Local Trust Registry
ED-Bridge supports **both** open-source publisher signing (so operators can verify *who* authored a release offline) and local TOFU pinning:

```bash
# 1. Plugin author generates an OpenSSL-compatible Ed25519 keypair once
edbridge keygen --out publisher.key --pub publisher.pub

# 2. Author signs a verified release -> writes detached plugin.sig.json
edbridge sign-plugin plugins/weather_alerts/plugin.py --key publisher.key --publisher "WeatherOrg" --strict

# 3. Operator pins the author's public key once -> all future signed releases verify automatically
edbridge trust-key --official                                      # Official ED-Bridge publisher key (explicit opt-in)
edbridge trust-key publisher.pub --publisher "WeatherOrg"          # Third-party publisher key
edbridge trust-key --list
```

Or, for local/self-authored plugins without a publisher keypair, pin directly via the local HKDF+HMAC registry:
```bash
edbridge trust-plugin plugins/weather_alerts/plugin.py --strict
edbridge trust-plugin --list
edbridge trust-plugin --revoke weather_alerts
```

At every startup and hot-reload:
- **Tampered plugins** (modified source file, modified package `.py`/`.pyd`/`.so` module, modified manifest, or invalid Ed25519/HMAC signature) are **always blocked before `initialize()` and `register()`**, regardless of trust mode.
- **Unsigned external plugins** emit an alignment warning in `app.plugin_trust_mode: "warn"`, or are **hard-blocked before `initialize()`** in `app.plugin_trust_mode: "strict"`.

### B. Ephemeral Session Keys, CloudEvents 1.0, Standard Webhooks & Network Security
1. **In-Process EventBus Signing (`app.require_signed_bus: true`, enabled by default):**
   - Every enabled plugin receives a unique ephemeral 256-bit HKDF-derived session key bound to its `ScopedEventBus` (never exposed to plugin code).
   - Every `ctx.bus.publish(event)` call stamps `event.metadata["_sig"]` with `{sid, owner, seq, ts, hmac}` covering the canonical event envelope (`data`, `traits`, `context`, `metadata`, `extends`, `trigger_mode`, and `timestamp`) on a deep copy.
   - `EventBus.publish()` verifies the session ID, owner binding, finite clock-skew window (±60s), strictly monotonic sequence number, and constant-time HMAC-SHA256 before enqueuing.
2. **Wire / HTTP Ingest Handshake, CloudEvents 1.0 & Standard Webhooks v1:**
   - Remote ingest clients authenticate once with `Authorization: Bearer <ingest_token>` at `POST /api/v1/ingest/handshake` to obtain `{session_id, session_key, webhook_secret, expires_at}` (`webhook_secret` uses Standard Webhooks `whsec_<base64>` encoding).
   - Subsequent `POST /api/v1/ingest/events` calls authenticate using either:
     - **ED-Bridge Session Headers**: `X-EDBridge-Session`, `X-EDBridge-Timestamp` (±120s), `X-EDBridge-Nonce`, `X-EDBridge-Signature: sha256=<HMAC-SHA256>`
     - **Standard Webhooks v1 (`standardwebhooks.com`)**: `X-EDBridge-Session`, `webhook-id`, `webhook-timestamp` (integer Unix seconds), `webhook-signature: v1,<base64(HMAC-SHA256)>` (supports space-delimited rotated signatures and `whsec_<base64>` secrets)
   - **Native CNCF CloudEvents 1.0 HTTP Binding**: `/api/v1/ingest/events` natively accepts Structured (`application/cloudevents+json`, including `data_base64`), Batch (`application/cloudevents-batch+json`), and Binary (`ce-*` headers) requests; all extension attributes emitted by `to_cloudevent()` / `to_cloudevent_headers()` strictly use primitive values.
   - **TLS & Proxy Guardrail (`interfaces.http.require_tls_for_remote_ingest: true`)**: Non-localhost ingest calls over plaintext HTTP are rejected with HTTP 403 unless `request.secure` is true or a configured reverse proxy in `interfaces.http.trusted_proxies` sets `X-Forwarded-Proto: https`.
3. **Outbound SSRF & Network Policy (`app.network` + `edbridge.sdk.safe_request`):**
   - `ctx.validate_url(url)` and `safe_request(session, method, url, policy=ctx.network_policy)` validate schemes, DNS-resolved IPs (including IPv4-mapped IPv6), and every redirect hop while stripping `Authorization`/`Cookie` on cross-origin redirects.
   - Link-local / cloud metadata ranges (`169.254.0.0/16`, `fe80::/10`) are blocked by default; private/loopback networks are auto-blocked in `remote` mode unless explicitly allowlisted in `app.network.allowed_hosts`.

### C. Declarative Web Studio UI Metadata (`PluginManifest.studio`) & AI Skills (`PluginManifest.skills`)
Plugins can contribute first-run Setup Wizard fields (`StudioSetupField`), sidebar tabs (`StudioTabSpec`), target helper buttons (`StudioTargetAction`), Report Builder presets (`StudioTemplatePreset`), pluggable editors (`StudioEditorSpec`), and sample-replay actions (`StudioSampleReplaySpec`) directly through `PluginManifest.studio` — keeping core Web Studio 100% domain-agnostic.

Plugins can also declare domain-specific AI playbooks via `PluginManifest.skills` (`PluginSkillSpec`, pointing to a `SKILL.md` file inside the plugin package or inline Markdown). When the plugin passes the active `ai.skill_trust_mode` authorization gate (`builtin`, `publisher_signed` Ed25519, or `signed` local HMAC in default `verified` mode), Core registers each skill under `<plugin_id>:<skill_id>` in the isolated AI Skills Library (`src/edbridge/ai/skills.py`). See [AI Assistant & Orchestrator Guide](ai_orchestrator.md) and [Bridge Pack Format v1.0](pack_format.md).

### D. Out-of-Process Isolated Plugin Host (JSON-RPC 2.0 over stdio)
To run untrusted or polyglot plugins (Python, Node.js, Go, Rust) completely isolated from host memory and secrets, spawn them via `SubprocessPluginProxy`:

```python
from edbridge.sdk import SubprocessPluginProxy

# Run any existing Python SimplePlugin/BridgePlugin in an isolated secret-scrubbed OS process:
proxy = await SubprocessPluginProxy.from_python_spec("plugins/weather_alerts/plugin.py")

# Or connect any polyglot JSON-RPC 2.0 plugin executable:
proxy = await SubprocessPluginProxy.probe_and_create(["node", "plugins/custom/worker.js"])
```

Every stdin/stdout NDJSON frame carries a bidirectional HKDF-derived HMAC-SHA256 `_auth` tag with monotonic sequence numbers, and parent secrets are scrubbed from the subprocess environment.

---

## 4. Public Import Surface & Low-Level `BridgePlugin` Contract

Always import from **`edbridge.sdk`** (never from internal `edbridge.core.*` modules):

```python
from edbridge.sdk import (
    PLUGIN_API_VERSION,
    BridgePlugin,
    SimplePlugin,
    ContextProvider,
    DeliveryReceipt,
    EventFilter,
    EventIngestor,
    EventSink,
    EventSource,
    InternalEvent,
    MessageFormatter,
    MutationSink,
    OutboundMessage,
    Permission,
    PluginContext,
    PluginManifest,
    PluginProvides,
    PluginRegistry,
    PluginRequires,
    Target,
    TargetPoller,
    TypeDescriptor,
    poller,
    sink,
    enricher,
    ingestor,
    formatter,
)
```

### Mandatory Rules (Enforced by `PluginRegistry` & `verify-plugin`)
1. **Subclass `BridgePlugin` (or `SimplePlugin`)** with zero-argument `__init__(self) -> None`.
2. **Declare `plugin_id`** — lowercase slug matching `^[a-z][a-z0-9_]*$`.
3. **Declare an explicit `manifest = PluginManifest(...)`** (auto-generated by `SimplePlugin`) with matching `plugin_id`, valid SemVer `version`, supported `api_version` (`"1.0"`), permissions, and `provides` listing every capability key registered in `register()`.
4. **Use only scoped handles on `PluginContext`** (`ctx.state`, `ctx.bus`, `ctx.timers`, `ctx.settings`, `ctx.targets`, `ctx.logger`).
5. **Register strictly typed ABC capability objects** — passing non-conforming objects raises `TypeError`.
6. **Zero cross-plugin imports** — communicate exclusively via `InternalEvent`, Core Traits, `TypeDescriptor`, or CloudEvents 1.0 envelopes (`event.to_cloudevent()` / `InternalEvent.from_cloudevent(payload)`).

### Outbox-First `EventSink` & `DeliveryReceipt` Semantics
All outbound deliveries pass through Core's single SQLite outbox sender (`Pipeline.send_claimed`). When implementing an `EventSink.send()`, populate `DeliveryReceipt` accurately so retries, rate limits, and crash recovery behave safely:
- `disposition`: `"accepted"` on external 2xx acceptance (never retry after 2xx even if decoding the response body fails), `"uncertain"` when a non-idempotent `create` fails after the request may have reached the destination (triggers admin reconciliation instead of blind duplicate reposts), or omit/`"retry_queued"` on clean pre-acceptance errors.
- `operation`: `"create"` (POST) vs `"edit"` (idempotent PATCH/PUT), used by lease recovery to avoid duplicate creates.
- `retry_after_seconds`: Upstream rate-limit delay (e.g. HTTP 429 `Retry-After`), persisted durably in `delivery_rate_limits`.
- `external_message_id` / `updated`: Return the destination's scalar message ID when creating or editing `update_or_create` messages.

### API Versioning Rules (`api_version`)
- **MAJOR (`1.x` -> `2.0`):** Breaking changes to `BridgePlugin` or capability ABCs. The host validates `manifest.api_version` at load time and refuses to start plugins targeting an unsupported major version.
- **MINOR (`1.0` -> `1.1`):** Backward-compatible additive hooks with safe defaults.

---

## 5. Optional `BridgePlugin` Integration Hooks

| Method | Return Type | Purpose |
|---|---|---|
| `async start()` | `None` | Start background watchers or spawn Core timers via `ctx.timers`. |
| `async stop()` | `None` | Close HTTP sessions, file handles, and background tasks cleanly. |
| `async health_check()` | `dict[str, Any]` | Must include `"ok": bool` plus optional `"detail"` or `"issues"`. |
| `config_schemas()` | `dict[str, Any]` | JSON Schema Draft 2020-12 dict (`"plugin"`, `"targets"`, `"destinations"`). |
| `async handle_action(action, payload)` | `dict[str, Any]` | Domain-specific RPC exposed at `POST /api/v1/plugins/{id}/actions/{action}`. |
| `default_targets()` | `list[Target]` | Auto-enabled data sources registered when the user has not overridden them. |
| `data_source_status()` | `dict[str, Any] \| None` | Readiness card shown in **Configuration → Data Sources**. |
| `active_context()` | `dict[str, Any] \| None` | Live session/context badge surfaced generically in Studio. |
| `bootstrap_config()` | `dict[str, Any] \| None` | Starter `config.yaml` entry when bootstrapping a fresh install. |
| `setup_contributions(answers)` | `dict[str, Any]` | Contributes `env`, `targets`, `destinations` during first-run setup. |
| `match_analyzed_target(probe)` | `dict[str, Any] \| None` | Recognizes a service URL probed by the **Target API Analyzer**. |

---

## 6. Verifying Conformance & Exporting Schemas

```bash
# Verify a drop-in plugin file
edbridge verify-plugin plugins/weather_alerts/plugin.py --strict

# Verify an installed Python package
edbridge verify-plugin my_edbridge_plugin.plugin:WeatherAlertsPlugin --strict

# Verify all built-in plugins
edbridge verify-plugin --all-builtins --strict

# Export the JSON Schema Draft 2020-12 PluginManifest schema
edbridge export-schema
```

Or run the async contract harness directly in `pytest`:

```python
from edbridge.sdk.testing import verify_plugin_contract
from my_edbridge_plugin.plugin import WeatherAlertsPlugin


async def test_plugin_conforms_to_sdk() -> None:
    result = await verify_plugin_contract(WeatherAlertsPlugin, allow_warnings=False)
    assert result.ok, result.errors
```

---

## 7. Distributing Plugins & Extension Suites

### Option A — Drop-In Folder (Works with Standalone `edbridge.exe` & Docker)
Place your module at `plugins/<plugin_name>/plugin.py`. ED-Bridge discovers it automatically on startup.

### Option B — Standard Python Package (PEP 621 Entry Point)
Publish a standard wheel declaring the `edbridge.plugins` entry-point group (generated automatically by `edbridge new-plugin`):

```toml
[project.entry-points."edbridge.plugins"]
weather_alerts = "my_edbridge_plugin.plugin:WeatherAlertsPlugin"
```

### Option C — Bundling Into a Published Bridge Pack (v1.0)
Package one or more single-file (`server/plugins/<id>/plugin.py:<Class>`) or multi-file Python package (`server/plugins/<pkg>/__init__.py:<Class>`) server plugins together with sandboxed Studio tabs, downloadable client companions, event schemas, starter recipes, AI `SKILL.md` playbooks, and branding/vocabulary overrides using `bridge-pack.yaml` (`edbridge new-pack <name>`). Multi-file pack packages load relative submodule imports with zero `.pyc` bytecode written to disk, and distribute directly through signed static `pack-index.json` catalogs (`edbridge install-pack <pack_id>`, `edbridge update-packs`). See [docs/pack_format.md](pack_format.md).

### Option D — Pairing With a Pre-Packaged Extension Suite
Drop a declarative `.yaml` or `.json` `ExtensionManifest` into `extensions/` alongside your plugin to bundle optional integrations, server groups, starter card templates, and campaigns with zero mandatory components.

---

## 8. Pluggable Report Builder Editors (`StudioEditorSpec`)

Web Studio's Report Builder routes every template slot through a unified `EditorRegistry` (defaulting to the lazy-loaded **Visual (TipTap)** ProseMirror editor with atomic `{{field}}` pills, plus **Visual (Lite)** and **Markdown** built-ins).

Any plugin can register a custom editor (Monaco, CodeMirror, Lexical, Milkdown, custom visual block editor, etc.) by declaring `StudioEditorSpec` entries on `PluginManifest.studio.editors` and placing its HTML/JS bundle inside a sibling `studio_assets/` directory:

```python
from edbridge.sdk import PluginManifest, PluginStudioConfig, StudioEditorSpec

PluginManifest(
    plugin_id="my_editor",
    name="My Custom Editor",
    studio=PluginStudioConfig(
        editors=[
            StudioEditorSpec(
                editor_id="my_editor.wysiwyg",
                label="My Editor",
                description="Custom sandboxed editor",
                entry_asset="editor.html",
            )
        ]
    ),
)
```

### Sandboxed `iframe` JSON-RPC 2.0 Protocol
Plugin editor assets are served from `/api/v1/plugins/{plugin_id}/editor-assets/{asset_path}` with strict CSP (`connect-src 'none'`) and rendered inside `<iframe sandbox="allow-scripts">` (opaque origin — no access to cookies, `localStorage`, or `/api/v1/*`). Communication uses JSON-RPC 2.0 `postMessage`:

- **Plugin → Host**
  - `edbridge.editor.ready` `{ height? }` — signals the iframe is ready for initialization.
  - `edbridge.editor.change` `{ token, value }` — emits updated CommonMark + `{{field}}` text.
  - `edbridge.editor.focus` `{ token }` — tells Studio which template slot is currently focused.
  - `edbridge.editor.resize` `{ token, height }` — requests iframe height adjustment (`36`–`600` px).
- **Host → Plugin**
  - `edbridge.editor.init` `{ token, value, singleLine, placeholder, formatSpec, theme }`
  - `edbridge.editor.setValue` `{ token, value }`
  - `edbridge.editor.insertSnippet` `{ token, snippet }`
  - `edbridge.editor.applyFormat` `{ token, action }` (`bold`, `italic`, `underline`, `strike`, `code`, `codeblock`, `spoiler`, `h1`, `h2`, `h3`, `subtext`, `ul`, `ol`, `quote`, `hr`, `newline`, `gap`, `link`)
  - `edbridge.editor.focus` `{ token }`

---

## 9. Distributed Plugin Runtime (`subprocess` & `remote`)

Operators can isolate plugins out-of-process or host them on remote servers declaratively in `config.yaml`:

### A. Local Subprocess Isolation (`isolation: "subprocess"`)
Runs a Python or polyglot binary plugin in a separate OS process with a secret-scrubbed environment over HKDF+HMAC-signed stdio JSON-RPC 2.0:

```yaml
plugins:
  community_alert:
    enabled: true
    isolation: "subprocess"
    spec: "plugins/community_alert/plugin.py"   # or command: ["./my-go-plugin"]
    timeout_seconds: 15.0
```

### B. Remote Network Plugins (`isolation: "remote"`)
Connects to a remote JSON-RPC 2.0 HTTP(S) microservice protected by `app.network` SSRF validation and mutual **Standard Webhooks v1** HMAC-SHA256 signatures (`webhook-id`, `webhook-timestamp`, `webhook-signature`):

```bash
# Host any ED-Bridge plugin as a standalone microservice:
edbridge serve-plugin plugins/community_alert/plugin.py \
  --host 0.0.0.0 --port 8770 --secret "whsec_..."
```

```yaml
# Connect from any ED-Bridge host:
plugins:
  remote_ops:
    enabled: true
    isolation: "remote"
    endpoint: "https://plugins.squad.example/rpc"
    webhook_secret: "${REMOTE_OPS_WEBHOOK_SECRET}"
    timeout_seconds: 15.0
```

In `plugin_trust_mode: "strict"`, remote plugins MUST configure `webhook_secret`; unsigned remote endpoints are blocked before activation. If a remote plugin is temporarily unreachable on startup, fault isolation records its status without interrupting other plugins or routes.
