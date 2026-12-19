# ED-Bridge Public Plugin SDK (`edbridge.sdk`)

**Interface API Version:** `1.0` (`PLUGIN_API_VERSION = "1.0"`)  
**License:** MIT

Every ED-Bridge plugin — built-in or open-source third-party — **must** implement the published `BridgePlugin` interface and register strictly typed capabilities via `edbridge.sdk`. This gives the host strong guarantees around sandboxing, permissions, schema validation, and alignment while keeping the ecosystem open to any developer.

---

## 1. Public Import Surface & Stability Policy

Always import from **`edbridge.sdk`** (never from internal `edbridge.core.*` modules):

```python
from edbridge.sdk import (
    PLUGIN_API_VERSION,
    BridgePlugin,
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
)
```

### API Versioning Rules (`api_version`)
- **MAJOR (`1.x` -> `2.0`):** Breaking changes to `BridgePlugin` or capability ABCs. The host validates `manifest.api_version` at load time and refuses to start plugins targeting an unsupported major version.
- **MINOR (`1.0` -> `1.1`):** Backward-compatible additive hooks with safe defaults. Existing `1.0` plugins continue working without modification.
- **PEP 561 Typed:** ED-Bridge ships `py.typed`, so `mypy` and `pyright` type-check plugin implementations directly against `edbridge.sdk`.

---

## 2. Mandatory Plugin Contract

Every third-party plugin **must**:

1. **Subclass `BridgePlugin`** and support zero-argument instantiation (`__init__(self) -> None`).
2. **Declare `plugin_id`** — lowercase slug matching `^[a-z][a-z0-9_]*$`.
3. **Declare an explicit class-level `manifest = PluginManifest(...)`** with matching `plugin_id`, valid semver `version`, supported `api_version` (`"1.0"`), `required_permissions` / `optional_permissions`, and `provides` listing every capability key registered in `register()`.
4. **Implement `async def initialize(self, ctx: PluginContext) -> None`** — store `ctx` and create any async clients/state using only the permission-scoped handles on `ctx` (`ctx.state`, `ctx.bus`, `ctx.timers`, `ctx.settings`, `ctx.targets`, `ctx.logger`).
5. **Implement `def register(self, registry: PluginRegistry) -> None`** — register capability objects that subclass the official ABCs (`EventSource`, `EventIngestor`, `TargetPoller`, `ContextProvider`, `EventFilter`, `MessageFormatter`, `EventSink`, `MutationSink`, `TypeDescriptor`). Passing non-conforming objects raises `TypeError`.
6. **Respect alignment & isolation:**
   - Every capability key declared in `manifest.provides` must actually be registered (and vice versa).
   - Never collide with a capability key owned by another plugin (prefix keys with `<plugin_id>.<name>`).
   - Never import sibling plugins directly; communicate exclusively via `InternalEvent`, Core Traits, and `TypeDescriptor`.
   - Plugins that fail alignment checks are blocked from `start()` by `BridgeApp` and surfaced in the Web Studio diagnostics panel.

---

## 3. Minimal Complete Plugin Example

```python
"""Example third-party ED-Bridge plugin (poller + destination sink)."""

from __future__ import annotations

from typing import Any

from edbridge.sdk import (
    PLUGIN_API_VERSION,
    BridgePlugin,
    InternalEvent,
    Permission,
    PluginContext,
    PluginManifest,
    PluginProvides,
    PluginRegistry,
    Target,
    TargetPoller,
    TriggerMode,
    TypeDescriptor,
)


class HelloPoller(TargetPoller):
    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        name = str(target.settings.get("greeting_target", "Galaxy"))
        return [
            InternalEvent(
                event_type="hello.greeting",
                source_id="hello_world.greeter",
                target_id=target.target_id,
                trigger_mode=TriggerMode.TIMED,
                data={"message": f"Hello, {name}!"},
            )
        ]


class HelloWorldPlugin(BridgePlugin):
    plugin_id = "hello_world"
    version = "0.1.0"
    api_version = PLUGIN_API_VERSION
    description = "Minimal example plugin implementing the public BridgePlugin contract."
    default_permissions = (Permission.STATE_READ, Permission.STATE_WRITE)

    manifest = PluginManifest(
        plugin_id="hello_world",
        name="Hello World",
        version="0.1.0",
        api_version=PLUGIN_API_VERSION,
        description="Emits greeting events for demonstration and testing.",
        author="Your Name",
        license="MIT",
        tags=["example", "source"],
        group="custom_sources",
        optional_permissions=[Permission.STATE_READ, Permission.STATE_WRITE],
        provides=PluginProvides(
            pollers=["hello_world.greeter"],
            types=["hello.greeting"],
        ),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._poller: HelloPoller | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._poller = HelloPoller()

    def register(self, registry: PluginRegistry) -> None:
        assert self._poller is not None
        registry.register_poller("hello_world.greeter", self._poller)
        registry.register_type(
            TypeDescriptor(
                type_id="hello.greeting",
                extends="core.record",
                plugin_id=self.plugin_id,
                description="Greeting payload.",
                sample={
                    "event_type": "hello.greeting",
                    "source_id": "hello_world.greeter",
                    "data": {"message": "Hello, Galaxy!"},
                },
            )
        )

    def config_schemas(self) -> dict[str, Any]:
        return {
            "targets": {
                "hello_world.greeter": {
                    "type": "object",
                    "title": "Hello Greeter",
                    "properties": {
                        "greeting_target": {
                            "type": "string",
                            "title": "Who to greet",
                            "default": "Galaxy",
                        }
                    },
                }
            }
        }
```

---

## 4. Optional `BridgePlugin` Integration Hooks

| Method | Return Type | Purpose |
|---|---|---|
| `async start()` | `None` | Start background watchers or spawn Core timers via `ctx.timers`. |
| `async stop()` | `None` | Close HTTP sessions, file handles, and background tasks cleanly. |
| `async health_check()` | `dict[str, Any]` | Must include `"ok": bool` plus optional `"detail"` or `"issues"`. |
| `config_schemas()` | `dict[str, Any]` | JSON Schema dict with top-level keys `"plugin"`, `"targets"`, `"destinations"`. |
| `async handle_action(action, payload)` | `dict[str, Any]` | Domain-specific RPC exposed at `POST /api/v1/plugins/{id}/actions/{action}`. |
| `default_targets()` | `list[Target]` | Auto-enabled data sources registered when the user has not overridden them. |
| `data_source_status()` | `dict[str, Any] \| None` | Readiness card shown in **Configuration → Data Sources**. |
| `active_context()` | `dict[str, Any] \| None` | Live session/context badge surfaced generically in Studio. |
| `bootstrap_config()` | `dict[str, Any] \| None` | Starter `config.yaml` entry when bootstrapping a fresh install. |
| `setup_contributions(answers)` | `dict[str, Any]` | Contributes `env`, `targets`, `destinations` during first-run setup. |
| `match_analyzed_target(probe)` | `dict[str, Any] \| None` | Recognizes a service URL probed by the **Target API Analyzer**. |

---

## 5. Verifying Conformance (Required Before Publishing)

Run the official CLI verifier against your plugin file or Python import path:

```bash
# Verify a drop-in plugin file
edbridge verify-plugin plugins/hello_world/plugin.py --strict

# Verify an installed Python package
edbridge verify-plugin my_edbridge_plugin.plugin:HelloWorldPlugin --strict

# Verify all built-in plugins
edbridge verify-plugin --all-builtins
```

Or run the async contract harness directly in your `pytest` CI suite:

```python
from edbridge.sdk.testing import verify_plugin_contract
from my_edbridge_plugin.plugin import HelloWorldPlugin


async def test_plugin_conforms_to_sdk() -> None:
    result = await verify_plugin_contract(HelloWorldPlugin, allow_warnings=False)
    assert result.ok, result.errors
```

---

## 6. Distributing Plugins & Extension Suites

### Option A — Drop-In Folder (Works with Standalone `edbridge.exe` & Docker)
Place your module at:
```text
plugins/<plugin_name>/plugin.py
```
ED-Bridge automatically discovers any `BridgePlugin` subclass in `plugin.py` at startup.

### Option B — Python Package (`pyproject.toml` Entry Point)
Publish a standard wheel declaring the `edbridge.plugins` entry-point group:

```toml
[project.entry-points."edbridge.plugins"]
hello_world = "my_edbridge_plugin.plugin:HelloWorldPlugin"
```

### Option C — Pairing With a Pre-Packaged Extension Suite
Drop a declarative `.yaml` or `.json` `ExtensionManifest` into `extensions/` alongside your plugin to bundle default plugin toggles, optional integrations, server groups, starter card templates, and campaigns with zero mandatory components.
