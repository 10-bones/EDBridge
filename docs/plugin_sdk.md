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
| **Schemas** | **JSON Schema Draft 2020-12** | All `config_schemas()` and the `PluginManifest` schema (`edbridge export-schema` / `GET /api/v1/schemas/plugin-manifest.json`). |
| **Event Envelopes** | **CNCF CloudEvents 1.0** | `InternalEvent.to_cloudevent()` / `InternalEvent.from_cloudevent()` with RFC 3339 UTC timestamps. |
| **Key Derivation** | **RFC 5869 (HKDF-SHA256)** | Domain-separated key derivation for signed registry records, in-process EventBus sessions, and wire ingest sessions. |
| **Signal Authentication** | **RFC 2104 (HMAC-SHA256)** + **RFC 6750 (Bearer)** | Tamper-evident signed plugin registry, per-session EventBus signal MACs, and signed HTTP ingest handshakes with replay protection. |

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

    @sink("weather_alerts.webhook", category=DestinationCategory.AUTOMATION)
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

ED-Bridge enforces two independent layers of cryptographic protection using Python standard-library primitives (zero heavy crypto dependencies):

### A. Signed Plugin Registry (`RegistrySigner` + `edbridge trust-plugin`)
When you pin a community plugin with `edbridge trust-plugin <spec>`:
1. ED-Bridge runs `verify_plugin_contract(..., require_manifest=True)` — non-conforming plugins are refused.
2. It computes SHA-256 fingerprints of the plugin's source files (`code_sha256`) and canonical `PluginManifest` JSON (`manifest_sha256`).
3. It signs the trust record with an installation-bound **HMAC-SHA256** key derived via **HKDF-SHA256 (RFC 5869)** from `EDBRIDGE_REGISTRY_SECRET` (or a persisted 256-bit CSPRNG secret in SQLite).
4. At every startup and hot-reload:
   - **Tampered plugins** (modified code, modified manifest, or forged signature) are **always blocked** from `start()`, regardless of trust mode.
   - **Unsigned external plugins** emit an alignment warning in default `app.plugin_trust_mode: "warn"` mode, or are **hard-blocked** when `app.plugin_trust_mode: "strict"` is set in `config.yaml`.

```bash
# Sign and trust a drop-in or installed plugin
edbridge trust-plugin plugins/weather_alerts/plugin.py --strict

# List all trusted plugins and their SHA-256 fingerprints
edbridge trust-plugin --list

# Revoke trust for a plugin
edbridge trust-plugin --revoke weather_alerts
```

### B. Ephemeral Session Keys & Anti-Hijack Signal Signing (`SessionKeyManager`)
1. **In-Process EventBus Signing (`app.require_signed_bus: true`, enabled by default):**
   - Every enabled plugin receives a unique ephemeral 256-bit HKDF-derived session key bound to its `ScopedEventBus` (never exposed to plugin code).
   - Every `ctx.bus.publish(event)` call stamps `event.metadata["_sig"]` with `{sid, owner, seq, ts, hmac}` covering the canonical event envelope and payload hash.
   - `EventBus.publish()` verifies the session ID, owner binding, clock-skew window (±60s), strictly monotonic sequence number (preventing replay), and constant-time HMAC-SHA256 before enqueuing. Spoofed, tampered, replayed, or unsigned signals raise `SignalSecurityError` and increment `bus_rejected`.
2. **Wire / HTTP Ingest Handshake & Signed Batches:**
   - Remote ingest clients (such as the EDMC companion plugin) authenticate once with `Authorization: Bearer <ingest_token>` at:
     ```http
     POST /api/v1/ingest/handshake
     ```
     and receive a short-lived `{session_id, session_key, expires_at, signature_algorithm: "HMAC-SHA256"}`.
   - Each subsequent `POST /api/v1/ingest/events` batch is signed over the raw UTF-8 request body without re-sending the static Bearer token:
     - `X-EDBridge-Session: <session_id>`
     - `X-EDBridge-Timestamp: <unix_epoch_seconds>` (±120s window)
     - `X-EDBridge-Nonce: <unique_hex_nonce>` (deduplicated within window to prevent replay)
     - `X-EDBridge-Signature: sha256=<HMAC-SHA256(session_key, f"{ts}.{nonce}.{raw_body}")>`
   - Set `require_signed_session: true` on any ingest target in `config.yaml` to reject legacy static-Bearer batch posts and require signed sessions exclusively.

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

### Option C — Pairing With a Pre-Packaged Extension Suite
Drop a declarative `.yaml` or `.json` `ExtensionManifest` into `extensions/` alongside your plugin to bundle optional integrations, server groups, starter card templates, and campaigns with zero mandatory components.
