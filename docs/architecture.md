# ED-Bridge Architecture Specification (v1)

## 1. Vision & Core Principles

**ED-Bridge** is an abstract, plugin-driven automation and event-bridging platform. While v1 ships with **Elite Dangerous**, **Raven Colonial**, and **Discord (Webhooks)** as its initial plugins, the core runtime has **zero game-specific or Discord-specific dependencies**.

To attach directly to a player's in-game progress in realtime, we will also build an **EDMC companion plugin** (for [Elite Dangerous Market Connector](https://github.com/EDCD/EDMarketConnector)). It runs inside EDMC alongside the game, receives every journal and status event as it happens, and streams those events to ED-Bridge (see [Section 5.3](#53-edmc-companion-plugin-edmc_pluginedbridge)). Local journal tailing stays available as a fallback for players who don't run EDMC.

### Architectural Pillars
1. **Abstract Core First:** The core understands only generic *Targets*, *Events*, *Timers*, *Routes*, *Outbound Messages*, *Plugins*, and *Access Interfaces*.
2. **Three Strict Layers:**
   * **Core Engine (`core/`):** Event bus, permissioned timer service, pipeline executor, target & plugin registries, SQLite state, and application facade.
   * **Plugins (`plugins/`):** Pluggable domain adapters (sources, pollers, enrichers, filters, formatters, sinks).
   * **Access Interfaces (`interfaces/`):** Decoupled external control surfaces (CLI, HTTP API, Web Button UI, and future Discord Bot / Stream Deck adapters) that operate the entire application through a single control facade.
3. **Permissioned Capabilities & Timer Spawns:** Plugins and interfaces receive a scoped runtime context with explicit permissions. Any permissioned plugin or interface can request cron, interval, or one-shot timers from the Core Timer Service to drive its own pull/push cycles.
4. **Unified Execution Modes:** Every route or workflow supports:
   * **Event-Driven:** Immediate or debounced/coalesced reaction to live events (e.g., ED Journal deliveries, ED ticks, or polled state changes).
   * **Timed (Cron / Interval):** Scheduled pull cycles, periodic target status checks, and timed event digests.
   * **Manual (On-Demand / Button Click):** Instant execution triggered via CLI, HTTP API, or the built-in one-click Web Control UI.

---

## 2. System Topology

```mermaid
flowchart LR
    subgraph Interfaces["Access Interfaces Layer"]
        CLI["CLI Interface"]
        HTTP["HTTP REST API"]
        WEB["Web Button Control UI"]
    end

    subgraph Core["Abstract Bridge Core"]
        APP["BridgeApp (Control Facade)"]
        PERM["Permission Guard & Scoped Contexts"]
        TIMERS["Core Timer Service (Cron / Interval / Oneshot)"]
        BUS["Async EventBus"]
        SCHED["Route Scheduler (Event / Timed / Manual)"]
        PIPE["Pipeline (Filter -> Enrich -> Format -> Post)"]
        TREG["Target Registry"]
        PREG["Plugin Registry"]
        STATE[("SQLite State Store")]
    end

    subgraph Game["Player Machine"]
        EDMC["EDMC Companion Plugin (realtime journal_entry / dashboard_entry)"]
    end

    subgraph Sources["Source & Poller Plugins"]
        ED["Elite Dangerous Plugin (EDMC Ingest + Journal Fallback + Session + Tick Tracker)"]
        RC["Raven Colonial Plugin (Batch Poller + Enricher + Formatter)"]
    end

    subgraph Sinks["Destination Plugins"]
        DISC["Discord Plugin (Webhook Sink: POST / PATCH)"]
    end

    CLI --> APP
    HTTP --> APP
    WEB --> HTTP
    EDMC -->|"POST /api/v1/ingest/events"| HTTP
    HTTP -->|"Ingested game events"| ED

    APP --> SCHED
    APP --> TIMERS
    APP --> TREG
    APP --> STATE

    PERM -.-> ED
    PERM -.-> RC
    PERM -.-> DISC
    PERM -.-> HTTP

    ED -->|"Request Timers"| TIMERS
    RC -->|"Request Timers"| TIMERS
    TIMERS -->|"Fire Pull / Tick / Push"| ED
    TIMERS -->|"Fire Pull / Tick / Push"| RC
    TIMERS -->|"Fire Scheduled Routes"| SCHED

    ED -->|"InternalEvent"| BUS
    RC -->|"InternalEvent"| BUS
    BUS --> SCHED
    SCHED --> PIPE
    PIPE <-->|"Enrich Context"| RC
    PIPE -->|"OutboundMessage"| DISC
    PIPE <--> STATE
    ED <--> STATE
    RC <--> STATE
    DISC <--> STATE
```

---

## 3. Core Layer (`src/edbridge/core/`)

### 3.1 Normalized Data Contracts (`core/events.py`)

All communication inside the core uses strict **Pydantic v2** models with timezone-aware UTC timestamps (`datetime.now(timezone.utc)`).

* **`TriggerMode` (Enum):** `event_driven` | `timed` | `manual`
* **`InternalEvent`:**
  * `event_id: str` (UUIDv4, for tracing & deduplication)
  * `event_type: str` (namespaced, e.g. `ed.journal.ColonisationContribution`, `ed.tick.weekly`, `ravencolonial.project.updated`)
  * `timestamp: datetime` (UTC)
  * `source_id: str` (plugin/instance ID that emitted it)
  * `target_id: Optional[str]` (registered target ID if applicable)
  * `trigger_mode: TriggerMode`
  * `data: dict[str, Any]` (normalized event payload)
  * `context: dict[str, Any]` (enrichment attached by `ContextProvider`s, namespaced by provider ID)
  * `metadata: dict[str, Any]` (dedupe keys, correlation IDs, raw tags)
* **`MessageField`:** `name: str`, `value: str`, `inline: bool = False`
* **`OutboundMessage`** (Destination-agnostic message contract):
  * `title: str`
  * `description: str = ""`
  * `fields: list[MessageField] = []`
  * `severity: Literal["info", "success", "warning", "error"] = "info"`
  * `color: Optional[int] = None`
  * `url: Optional[str] = None`
  * `footer: Optional[str] = None`
  * `timestamp: datetime`
  * `post_mode: Literal["create", "update_or_create"] = "create"`
  * `update_key: Optional[str] = None` (logical key used to locate & `PATCH` a previously posted message)
  * `extensions: dict[str, Any] = {}` (optional sink-specific hints without polluting core)
  * `actions: list[MessageAction] = []` (optional interactive controls; sinks that can't render them, such as plain webhooks, ignore them)
* **`MessageAction`** (destination-agnostic button): `label: str`, `action: Literal["trigger_route", "fire_timer", "link"]`, `ref: str` (route ID, timer ID, or URL), `style: Literal["primary", "secondary", "success", "danger", "link"] = "secondary"`. The core only describes *what* a button does. Each sink decides how to show it, and each access interface decides how a click becomes a `BridgeApp` call.

### 3.2 Permission & Capability Model (`core/permissions.py`)

Core never hands unrestricted internal references to plugins or access interfaces. Instead, every plugin and access interface receives a **scoped context** (`PluginContext` / `InterfaceContext`) backed by an explicit set of granted permissions configured in `config.yaml` (with safe plugin-declared defaults).

| Permission | Scope / Capability |
| :--- | :--- |
| `timer.spawn` | Request, pause, resume, and cancel timers owned by this plugin/interface. |
| `timer.manage_all` | Inspect or control timers owned by other components (reserved for Control Interfaces). |
| `event.publish` | Emit `InternalEvent` instances onto the `EventBus`. |
| `event.subscribe` | Subscribe to `InternalEvent` patterns on the `EventBus`. |
| `state.read` / `state.write` | Read/write scoped key-value state in SQLite (isolated by `owner_id` namespace). |
| `target.read` / `target.manage` | Inspect or dynamically register/unregister targets in `TargetRegistry`. |
| `route.trigger` | Manually trigger routes or ad-hoc target snapshots through `BridgeApp`. |
| `route.manage` | Pause, resume, or inspect route configurations and run history. |
| `event.ingest` | Submit external events through the HTTP ingest endpoint (granted to EDMC companion client tokens). |

Calling a restricted method without the matching permission raises `PermissionDeniedError` and logs an audit entry.

### 3.3 Core Timer Service — Permissioned Timer Spawns (`core/timers.py`)

Instead of plugins running ad-hoc `while True: asyncio.sleep(...)` loops, Core provides a centralized **`TimerService`** supporting cron expressions (`croniter`, timezone-aware, UTC default), fixed intervals, and one-shot delays.

* **Scoped API exposed via `ctx.timers` (requires `timer.spawn`):**
  * `spawn_cron(name, cron_expr, callback, *, timezone="UTC", overlap_policy="skip", metadata=None) -> TimerHandle`
  * `spawn_interval(name, seconds, callback, *, run_immediately=False, overlap_policy="skip", metadata=None) -> TimerHandle`
  * `spawn_oneshot(name, delay_seconds | run_at, callback, *, metadata=None) -> TimerHandle`
  * `pause(timer_id)` / `resume(timer_id)` / `cancel(timer_id)` / `fire_now(timer_id)`
* **Governance & Observability:**
  * Every timer records `timer_id`, `owner_id`, `name`, `schedule_spec`, `state` (`active` | `paused` | `running` | `cancelled`), `next_run_at`, `last_run_at`, `last_error`, and `run_count`.
  * **Overlap Protection:** Defaults to `skip` so a slow network pull never piles up concurrent identical runs.
  * **Automatic Cleanup:** When a plugin or interface stops, Core automatically cancels all timers owned by that `owner_id`.
  * **Full Visibility:** All active timers (whether spawned by a route, the ED tick tracker, or the Raven Colonial poller) are inspectable via CLI, HTTP API, and the Web Control UI.

### 3.4 Target Registry (`core/targets.py`)

A **Target** is any registered entity the bridge monitors, tracks, or queries:
* Defined declaratively under `targets:` in `config.yaml` (and optionally discovered/updated dynamically by permissioned plugins, e.g., auto-discovering active builds for a Raven Colonial Commander).
* Every target has a unique `target_id`, `plugin` type (e.g., `elite_dangerous.journal`, `raven_colonial.project`, `raven_colonial.system`, `raven_colonial.cmdr`, `raven_colonial.chain`, `raven_colonial.fc`), `tags`, and plugin-validated `settings`.

### 3.5 Async EventBus (`core/bus.py`) & Outbound Network Policy (`core/net.py`)

* Backed by an `asyncio.Queue` with **bounded parallel subscriber concurrency** (`app.bus_max_concurrency`, default `16`), per-handler timeout protection (`app.bus_handler_timeout_seconds`, default `30s`), and graceful drain on shutdown so a slow outbound API or rate-limited sink cannot stall unrelated routes.
* Supports wildcard topic matching (`ed.journal.*`, `ed.tick.*`, `ravencolonial.project.*`, `*`) with per-subscriber fault isolation and optional ephemeral HKDF+HMAC envelope verification (`app.require_signed_bus: true`).
* All outbound HTTP requests in core (`api_analyzer.py`) and built-in HTTP plugins flow through `core/net.py` (`validate_outbound_url` / `safe_request`), enforcing mode-aware SSRF rules (blocking cloud metadata/link-local everywhere, auto-blocking private/loopback networks in `remote` mode unless explicitly allowlisted, validating DNS-resolved IPs and redirect hops, and stripping auth headers across origins).

### 3.6 Route Scheduler & Pipeline (`core/scheduler.py`, `core/pipeline.py`)

A **Route** declaratively connects **Targets / Events → Filter → Enrich → Format → Destination** under an execution policy:

1. **Trigger Modes:**
   * `event_driven`: Subscribes to matching `InternalEvent`s.
     * `debounce_seconds: 0` → dispatches immediately.
     * `debounce_seconds > 0` → buffers incoming events for that route/key and flushes them together once the quiet window expires (prevents Discord spam during multi-load hauling).
   * `timed`: Spawns a Core timer (`cron` or `interval_seconds`). Supports two actions:
     * `action: poll` → invokes each target's `TargetPoller.poll(target, force=...)`, optionally skipping egress if `only_if_changed: true` and nothing changed.
     * `action: digest` → drains buffered events stored in SQLite since the last tick and passes the batch to the formatter.
   * `manual`: Any route (even `event_driven` or `timed`, or a `manual`-only route) can be triggered on demand via `BridgeApp.trigger_route(route_id, force=True, dry_run=False)`.
2. **Pipeline Execution (`core/pipeline.py`):**
   * **Filter:** Matches `event_types`, registered target filters, minimum thresholds (e.g. minimum tonnage), or deduplication keys.
   * **Enrich (Sequential):** Runs configured `ContextProvider`s in order; a provider failure is logged and isolated so delivery can degrade gracefully or retry per policy.
   * **Format:** Invokes the configured `MessageFormatter` (supports both single-event `format_event(event)` and batch `format_batch(events)`), returning one or more `OutboundMessage` objects.
   * **Post (Isolated Fan-out):** Delivers `OutboundMessage`(s) to one or more `EventSink` destinations (`asyncio.gather(..., return_exceptions=True)`), recording execution outcome in `run_history`.
   * **Dry-Run Mode:** Executes Pull/Filter/Enrich/Format and returns the rendered `OutboundMessage` + sink preview payload **without** posting externally.

### 3.7 Plugin Interfaces & Registry (`core/interfaces.py`, `core/registry.py`)

A single plugin package implements `BridgePlugin` and registers any combination of capability classes:
* `EventSource` — Push/stream producer (`start()`, `stop()`).
* `TargetPoller` — On-demand / scheduled fetcher for registered targets (`poll(target, *, force: bool = False) -> list[InternalEvent]`).
* `ContextProvider` — Event enricher (`enrich(event: InternalEvent) -> InternalEvent`).
* `EventFilter` — Predicate filter (`matches(event: InternalEvent) -> bool`).
* `MessageFormatter` — Maps `InternalEvent` or `list[InternalEvent]` → `list[OutboundMessage]`.
* `EventSink` — Destination publisher (`send(message: OutboundMessage) -> DeliveryReceipt`).

**Discovery:** Built-in plugins under `src/edbridge/plugins/` register via the same `PluginRegistry` contract as third-party plugins discovered via Python `importlib.metadata.entry_points(group="edbridge.plugins")`.

### 3.8 Persistent State Store (`core/state.py` — SQLite)

Single lightweight local SQLite file (e.g., `data/edbridge.db`, WAL mode, accessed via `aiosqlite` or serialized async executor):
* `plugin_state(owner_id, key, value_json, updated_at)` — Journal `{file, offset}` checkpoints, ED tick timestamps, Raven Colonial `{buildId: last_timestamp}` cache.
* `event_buffer(id, route_id, event_json, created_at)` — Durable buffer for debounced batches and timed digests across restarts.
* `posted_messages(destination_id, update_key, external_message_id, updated_at)` — Enables Discord `PATCH` live-updating embeds.
* `run_history(run_id, route_id, trigger_mode, status, events_in, messages_out, duration_ms, error, created_at)` — Powers status/audit views in CLI & Web UI.

### 3.9 Configuration & Secrets (`core/config.py`)

* Loads `.env` (via `python-dotenv`) and `config.yaml` (via `PyYAML`).
* Expands `${ENV_VAR}` placeholders before Pydantic validation (fails fast at startup if required env vars are missing).
* Validates plugin-specific configs against each plugin's Pydantic `ConfigModel`.

---

## 4. Access Interfaces Layer (`src/edbridge/interfaces/`)

All external ways of operating ED-Bridge are separated into clean **Access Interfaces** sitting strictly above **`BridgeApp` (the Application Control Facade)**. Neither Core nor Plugins know which interface invoked an action.

### 4.1 Application Control Facade (`core/app.py`)
`BridgeApp` exposes the unified control contract:
* Lifecycle: `startup()`, `run_forever()`, `shutdown()`
* Inspection: `get_status()`, `list_plugins()`, `list_targets()`, `list_routes()`, `list_timers()`, `get_run_history(limit)`
* Actions: `trigger_route(route_id, *, force=True, dry_run=False)`, `fire_timer(timer_id)`, `pause_route(route_id)`, `resume_route(route_id)`, `check_health()`

### 4.2 CLI Interface (`interfaces/cli/`)
Built as a dedicated access interface (`edbridge` console script):
* `edbridge run [--config config.yaml]` — Starts the async bridge daemon, plugins, timers, and enabled access interfaces (such as HTTP/Web UI).
* `edbridge trigger <route_id> [--dry-run] [--remote http://127.0.0.1:8765]` — Triggers a route manually (either live against the running daemon via HTTP, or standalone one-shot in-process).
* `edbridge status` / `edbridge timers` / `edbridge history` — Queries daemon status, next timer fire times, and recent posts.
* `edbridge validate` — Validates `config.yaml`, `${ENV}` variables, and all plugin schemas without starting loops.
* `edbridge check` — Runs connectivity & auth checks (verifies local ED journal path, Raven Colonial `rcc-key` via `/api/Cmdr/_`, and Discord webhook reachability).
* `edbridge plugins` — Lists discovered plugins and their registered capabilities & default permissions.

### 4.3 HTTP Control Interface (`interfaces/http/`)
An `aiohttp.web` server (bound to `127.0.0.1:8765` by default, with optional Bearer token auth `EDBRIDGE_API_TOKEN` for remote/scripted access):
* `GET /api/v1/health` — Liveness & plugin health checks.
* `GET /api/v1/status` — Summary of uptime, plugins, targets, routes, and active timers.
* `GET /api/v1/routes` — Route definitions, modes, schedules, and pause state.
* `POST /api/v1/routes/{route_id}/trigger` — Manual trigger (`{"force": true, "dry_run": false}`) returning `ExecutionResult` + rendered preview.
* `POST /api/v1/routes/{route_id}/pause` & `/resume` — Toggle routes at runtime.
* `GET /api/v1/targets` — Registered targets and last-seen state.
* `GET /api/v1/timers` & `POST /api/v1/timers/{timer_id}/fire` — Live view of all Core-spawned timers (ED ticks, RC pollers, timed routes) with manual fire support.
* `GET /api/v1/history` — Recent route executions and delivery statuses.
* `POST /api/v1/ingest/events` — **Realtime ingress** for external producers such as the EDMC companion plugin. Takes a batch of raw game events, authenticated with a per-client ingest token (`EDBRIDGE_INGEST_TOKEN`) and the `event.ingest` permission. The HTTP interface passes the batch to whichever source plugin claims the `source` field (e.g. `elite_dangerous.edmc`). It never interprets game data itself.
* `GET /api/v1/ingest/ping` — Lightweight handshake the EDMC plugin uses to show connection status and check protocol version.

### 4.4 Lightweight Web Button Control UI (`interfaces/http/ui.py`)
Served directly by the HTTP interface at `GET /` (zero Node/npm build chain—clean static HTML/CSS/JS):
* Displays registered **Targets**, active **Timers** (with live countdown to next tick/poll), and **Routes**.
* Provides **one-click manual trigger buttons** (`Trigger Now` and `Dry Run`) for every route and timer, plus a live feed of recent run results and errors.
* Because it calls the exact same `/api/v1/...` HTTP endpoints, Stream Deck buttons, curl scripts, or a future Discord Bot plugin all share the exact same control surface.

### 4.5 Discord App Interface (planned for v2, `interfaces/discord_app/`)

A Discord App (bot) is another **access interface**, in the same layer as the CLI and HTTP. It lets players run ED-Bridge from inside Discord with slash commands and buttons. It calls the same `BridgeApp` methods, so no core changes are needed. Built to Discord's [getting started guide](https://docs.discord.com/developers/quick-start/getting-started).

* **Slash commands** (registered with `PUT /applications/{app_id}/commands`, global or per-guild):
  * `/edbridge status` shows the bridge status, targets, and next timers (ephemeral reply).
  * `/edbridge trigger route:<autocomplete>` triggers a route on demand.
  * `/edbridge build [name]` posts the current Raven Colonial progress for a build.
* **Buttons on posted messages:** `MessageAction`s on an `OutboundMessage` become Discord buttons. The `custom_id` encodes the action, e.g. `edb:trigger:live_status_board`. A click (interaction type `3`, `MESSAGE_COMPONENT`) becomes `BridgeApp.trigger_route(...)`, so a status board can carry its own **Refresh** button.
* **How interactions arrive (pick one per install):**
  * **Gateway (WebSocket), the default:** ED-Bridge connects outbound to Discord, so it works on a home PC with no public URL, port forwarding, or tunnel. Only non-privileged intents are needed (no message content).
  * **HTTP interactions endpoint:** Discord POSTs to `/discord/interactions` on the HTTP interface. This needs a public HTTPS URL (a hosted server, or a tunnel such as ngrok during development). Every request must have its `X-Signature-Ed25519` / `X-Signature-Timestamp` verified against the app's **Public Key**, and `PING` must be answered.
* **Credentials:** `DISCORD_APP_ID`, `DISCORD_PUBLIC_KEY`, and `DISCORD_BOT_TOKEN` are loaded from `.env` and never committed or logged. Discord treats the bot token as highly sensitive.
* **Installation:** Guild install with the `bot` and `applications.commands` scopes and minimal bot permissions (`Send Messages`, `Embed Links`, `View Channel`).
* **Who can click what:** The interface's `InterfaceContext` is granted `route.trigger` (and optionally `route.manage`). Config maps Discord role IDs to the routes they may trigger or pause. Denied clicks get an ephemeral "not allowed" reply and are written to the audit log.
* **Responses:** Commands are acknowledged within Discord's 3-second window. Slow work (such as a Raven Colonial poll) uses a deferred response, then edits the original reply.

---

## 5. Initial Plugins Specification (`src/edbridge/plugins/`)

### 5.1 Elite Dangerous Plugin (`plugins/elite_dangerous/`)
* **Default Permissions:** `timer.spawn`, `event.publish`, `state.read`, `state.write`.
* **Target Types:**
  * `elite_dangerous.edmc`: **Primary realtime source.** Accepts events pushed by the EDMC companion plugin through the ingest endpoint, keyed by Commander/FID, so several players' EDMC instances can feed one shared ED-Bridge.
  * `elite_dangerous.journal`: Local Saved Games journal folder watcher (fallback when EDMC isn't running, or when ED-Bridge runs on the gaming PC).
  * `elite_dangerous.ticks`: Tick tracker target (can run standalone even without a local journal).
* **Journal Watcher & Rollover (`journal.py`):**
  * Spawns a fast interval timer via `ctx.timers.spawn_interval(...)` (e.g., every 1–2s) to scan for new `Journal.*.log` files and read appended JSON lines asynchronously without blocking the event loop.
  * Persists `{filename, byte_offset}` checkpoints in SQLite (`ctx.state`) so restarting ED-Bridge never replays old events (configurable `start_at_end: true` on first run).
* **Session State Tracker (`session.py`):**
  * Automatically tracks current `Commander`, `FID`, `SystemName`, `SystemAddress`, `StationName`, `MarketID`, and `Ship` from `Commander`, `LoadGame`, `Location`, `FSDJump`, `Docked`, and `Undocked`.
  * Attaches current session context to every emitted journal event so events like `ColonisationContribution` (which may omit station/commander names) arrive fully contextualized.
  * Normalizes commodity identifiers to lowercase language-agnostic keys (stripping `$..._name;`).
* **Tick Tracker (`ticks.py`):**
  * Spawns permissioned cron/interval timers via Core's `TimerService`:
    * **Weekly Maintenance / Colonisation / Powerplay Tick:** Cron schedule defaulting to Thursdays `07:00 UTC` (plus optional configurable pre-tick warning offset, e.g., `T-60m`) → emits `ed.tick.weekly` (and `ed.tick.weekly_warning`).
    * **Daily BGS Tick:** Supports either a configurable daily UTC cron schedule or polling a configured tick-status endpoint (e.g., EliteBGS `/api/ebgs/v5/ticks`), comparing against last recorded tick timestamp in SQLite → emits `ed.tick.bgs` whenever a new galaxy tick is confirmed.
* **Emitted Event Types:**
  * `ed.journal.ColonisationContribution`, `ed.journal.ColonisationConstructionDepot`, `ed.journal.Docked`, `ed.journal.FSDJump`, `ed.journal.CarrierJump`, `ed.journal.MarketBuy`, `ed.journal.MarketSell` (configurable allowlist)
  * `ed.tick.weekly`, `ed.tick.weekly_warning`, `ed.tick.bgs`

### 5.2 Raven Colonial Plugin (`plugins/raven_colonial/`)
* **Default Permissions:** `timer.spawn`, `event.publish`, `state.read`, `state.write`.
* **API Client (`client.py`):**
  * Base URL: `https://ravencolonial100-awcbdvabgze4c5cq.canadacentral-01.azurewebsites.net` (configurable).
  * Optional authentication via `rcc-key` header loaded from `${RAVEN_COLONIAL_API_KEY}` (configurable header name, defaulting to `rcc-key`).
  * Implements typed Pydantic response models directly matching `/openapi/v1.json`: `ProjectView`, `ProjectRef`, `SupplyStatsSummary`, `SupplyStats`, `FleetCarrierView`, `Chain`, `CmdrSettings`.
  * Enforces API conventions: lowercase commodity keys, lowercase URL-encoded commander names, retry with exponential backoff on transient 5xx/network errors.
* **Registered Target Types (`poller.py`):**
  * `raven_colonial.project` (`build_id`)
  * `raven_colonial.system` (`system_name` or `system_address` → queries `/api/System/{id64OrSystemName}`)
  * `raven_colonial.cmdr` (`cmdr` → auto-discovers active builds via `/api/Cmdr/{cmdr}/active` or `/refs`)
  * `raven_colonial.chain` (`chain_id` → `/api/Chain/{id}`)
  * `raven_colonial.fc` (`market_id` → `/api/FC/{marketId}`)
* **Smart Change-Detection Pull Cycle:**
  * Spawns a permissioned interval/cron timer via Core's `TimerService` (configurable, e.g., every 60s).
  * Collects all active `buildId`s across registered targets and performs **one lightweight batch call** (`POST /api/project/poll`).
  * Compares returned timestamps against SQLite `plugin_state`; only fetches full `GET /api/project/{buildId}` + `GET /api/project/{buildId}/stats` (or batch `POST /api/project/stats`) when a build changed (or when `force=True` on timed/manual runs).
  * Computes deltas (cargo delivered since last snapshot, completion state transitions) and emits `ravencolonial.project.updated`, `ravencolonial.project.completed`, or `ravencolonial.project.snapshot`.
* **Context Provider (`enricher.py`):**
  * Enriches local `ed.journal.ColonisationContribution` and `ed.journal.ColonisationConstructionDepot` events.
  * Automatically resolves `buildId` via `GET /api/System/{systemAddress}/{marketId}` (cached in memory/SQLite) and attaches `ProjectView` + `SupplyStatsSummary` under `event.context["raven_colonial"]`.
* **Formatters (`formatters.py`):**
  * Produces generic `OutboundMessage`s (completely Discord-agnostic):
    * `raven_colonial.delivery`: Single or debounced delivery update (who hauled what, tonnage delta, updated % progress bar, remaining tonnage, top remaining commodities).
    * `raven_colonial.status`: Live project/system/chain status board (progress %, remaining top needs, linked Fleet Carriers, top haulers leaderboard, due timer).
    * `raven_colonial.digest`: Aggregated summary across a timed window or weekly tick.
* **Opt-In Recorder Sink (`recorder.py` — `raven_colonial.recorder`, disabled by default):**
  * Allows ED-Bridge to **automatically record** in-game progress back to Raven Colonial for players who are *not* already running SrvSurvey or `EDMC-Ravencolonial`:
    * `ed.journal.ColonisationContribution` → `POST /api/system/{id64}/{marketId}/contribute/{cmdr}` (credits commander delivery history).
    * `ed.journal.ColonisationConstructionDepot` → `PATCH /api/project/{buildId}` to update remaining commodity counts (and `POST /api/project/{buildId}/complete` when `constructionComplete: true`).
    * Never calls `/supply/` alongside `ColonisationConstructionDepot` updates (per Raven Colonial docs, to prevent double-reducing commodity counts).
  * **Duplicate-record safeguard:** Disabled by default (`enabled: false`). Both the server config and the EDMC client's `auto_record` flag must allow recording before any write request is sent, preventing double-credited deliveries when a player already uses another Raven Colonial uploader.

### 5.3 EDMC Companion Plugin (`edmc_plugin/EDBridge/`)

A separate, small plugin installed into the player's EDMC `plugins` folder (`%LOCALAPPDATA%\EDMarketConnector\plugins\EDBridge` on Windows). Its only job is to capture in-game progress in realtime and forward it to ED-Bridge. All filtering, enrichment, formatting, and posting stays in ED-Bridge. It is built to EDCD's [PLUGINS.md](https://github.com/EDCD/EDMarketConnector/blob/main/PLUGINS.md) spec.

* **Minimum EDMC version: 5.8.0.** From that version, `state` includes `SystemAddress`, `SystemName`, `StarPos`, `StationName`, `MarketID`, and `StationType`. That's exactly what Raven Colonial needs to look up a build (`/api/System/{id64}/{marketId}`) without ED-Bridge rebuilding session state. On startup the plugin reads `config.appversion()` and shows a warning instead of loading on older versions.
* **EDMC Hooks Used (`load.py`):**
  * `plugin_start3(plugin_dir) -> "EDBridge"`: Loads settings, opens the spool, and starts the sender thread. The returned name becomes the settings tab title.
  * `plugin_stop()`: Tells the worker to flush and stop, then `join()`s it with a short timeout. It makes no tkinter calls, because EDMC is shutting down.
  * `journal_entry(cmdr, is_beta, system, station, entry, state)`: Main realtime hook. Runs on the tkinter main thread, so it only filters against the allowlist, takes a small slice of `state` (FID, ship, cargo, system/station/market IDs), and enqueues. It returns `None`, or a short error string for EDMC's status bar.
  * Synthetic events: `StartUp` (EDMC started while the game was running; `state` already holds the current location) and `ShutDown` (game stopped writing, e.g. a crash). Both are forwarded so ED-Bridge can mark the commander online/offline. Note the case: `ShutDown` is EDMC's, `Shutdown` is the game's.
  * `journal_entry_cqc(...)`: Implemented as a no-op so Arena (CQC) sessions are ignored.
  * `dashboard_entry(cmdr, is_beta, entry)`: Optional `Status.json` updates (about once a second in flight). Off by default. When enabled, only state changes such as docked/landed/carrier flags are forwarded, never the raw stream.
  * `capi_fleetcarrier(data)`: Optional opt-in. Forwards the player's fleet carrier cargo/location from Frontier CAPI so Raven Colonial carrier targets stay current. EDMC throttles these calls to about once every 15 minutes, and the plugin checks `data.source_host == SERVER_LIVE`.
  * `cmdr_data(data, is_beta)`: Not used in v1. `cmdr_data_legacy` is not implemented, so Legacy galaxy CAPI data is never sent.
  * `plugin_prefs(parent, cmdr, is_beta)` / `prefs_changed(cmdr, is_beta)`: Settings tab built with `myNotebook` widgets: ED-Bridge URL, ingest token, enable toggle, **Auto-record to Raven Colonial** (off by default, with duplicate-uploader warning for SrvSurvey / `EDMC-Ravencolonial` users), **Auto-post to Discord** (on by default), optional **Auto-start local ED-Bridge** command/path, event allowlist, dashboard/CAPI opt-ins, and a "Test connection" button that calls `/api/v1/ingest/ping`.
  * `plugin_app(parent)`: Returns a `(label, status)` pair of `tk.Label`s (or compact `tk.Frame`) for the EDMC main window (`EDBridge: Connected · Auto · 3 queued`, or `Paused` / error), with optional quick controls to pause/resume auto-posting mid-session or trigger a manual status post (if the token has `route.trigger`).
* **Gameplay Automation & Launch Modes:**
  * **Shared / Remote Server (default):** Install the plugin in EDMC, paste the squadron ED-Bridge URL and personal ingest token, and play. Events stream automatically during gameplay, spooling to SQLite if the network drops, and ED-Bridge handles recording, debouncing, scheduling, and posting.
  * **Local Auto-Start (optional, for solo players):** If a player runs ED-Bridge on the same PC, enabling auto-start makes `plugin_start3` check `/api/v1/ingest/ping` and, if unreachable, launch the configured `edbridge run` command in the background (hidden console on Windows via `CREATE_NO_WINDOW`). `plugin_stop` cleanly terminates it if configured to do so—so the player only has to open EDMC when starting Elite Dangerous.
* **Following EDMC's Rules:**
  * **HTTP uses `requests`, not `urllib`:** Requests go through `timeout_session.new_session()`. That gives a default timeout, EDMC's central User-Agent (`config.user_agent` plus `EDBridge/x.y.z`), and EDMC's up-to-date `certifi` root certificates. It also avoids the system-certificate-store failures EDCD warns about.
  * **Only supported imports:** `config` (`config`, `appname`, `appversion`, `user_agent`, `shutting_down`), `timeout_session`, `myNotebook as nb`, `theme`, `plug` (only `show_error()`), `monitor` (only `game_running()` / `is_live_galaxy()`), `companion` (`SERVER_LIVE`), plus the stdlib modules EDMC bundles (`json`, `threading`, `queue`, `sqlite3`, `logging`, `uuid`, `hashlib`). No third-party packages are vendored in v1.
  * **Worker thread for all network I/O:** Like EDMC's own EDSM plugin, the hooks put work on a `queue.Queue` and a daemon thread batches events (every ~1s or 25 events) and POSTs them to `/api/v1/ingest/events`.
  * **tkinter only on the main thread:** The worker never touches widgets. It updates a small thread-safe status object and calls `event_generate('<<EDBridgeStatus>>', when='tail')`, which is bound with `bind_all` in `plugin_app` to refresh the label. It skips this whenever `config.shutting_down` is true (read as a property, not called), as the docs require.
  * **Errors:** Routine status goes on the plugin's own label. Only real problems (bad token, protocol mismatch) use `plug.show_error()`, because that status area is shared and plays EDMC's error sound.
  * **Settings:** Stored with `config.set` / `config.get_str` / `config.get_bool` / `config.get_list`, and every key is prefixed with `edbridge_` (`edbridge_url`, `edbridge_token`, `edbridge_enabled`, `edbridge_events`, ...) so they can't clash with EDMC or other plugins.
  * **Logging:** Uses the per-plugin logger `logging.getLogger(f'{appname}.{plugin_name}')`, with `plugin_name` taken from the folder name as the docs require. No `print()` calls.
  * **Versioning:** `load.py` defines `VERSION = "0.1.0"` (semver) for the EDMC Plugin Browser and future auto-updates. The same value goes in the wire protocol's `client.plugin_version`.
  * **Module naming:** The folder name `EDBridge` is importable (no hyphens or dots). Helper modules get unique prefixed names (`edbridge_sender.py`, `edbridge_spool.py`) and are imported from inside the plugin, so they can't collide with another plugin's module of the same name.
* **Resilient Delivery:**
  * Bounded in-memory queue, plus an on-disk spool in a `sqlite3` file in the plugin folder (`sqlite3` is explicitly bundled by EDMC). Progress made while ED-Bridge or the network is down is kept and replayed in order.
  * Exponential backoff with jitter. `401`/`403` responses stop sending and show an error instead of retrying forever.
  * Each event gets a stable `event_id`: a hash of FID + journal `timestamp` + `event` + the entry's content. Replays after restarts or retries then deduplicate cleanly in ED-Bridge.
* **Privacy and Safety:** Skips beta events (`is_beta`) and non-Live galaxies (`monitor.is_live_galaxy()`) by default. Only allowlisted event types are sent (colonisation, docking, jumps, market, carrier, cargo). The token never appears in logs.
* **Testing:** Uses EDMC's built-in debug webserver. When `edbridge` is in `config.debug_senders` (launch EDMC with `--debug-sender edbridge`), the plugin sends to `http://{DEBUG_WEBSERVER_HOST}:{DEBUG_WEBSERVER_PORT}/edbridge` and payloads are logged under `%TEMP%\EDMarketConnector\http_debug\`. Because EDMC's Windows build only bundles some of the stdlib, the plugin is always tested against a real Windows EDMC install, not just a source checkout.
* **Wire Protocol (`protocol_version: 1`):**
  ```json
  {
    "protocol_version": 1,
    "source": "elite_dangerous.edmc",
    "client": {"plugin_version": "0.1.0", "edmc_version": "5.x"},
    "commander": {"name": "CMDR Name", "fid": "F123456"},
    "options": {"auto_record": false, "auto_post": true},
    "events": [
      {
        "event_id": "sha256-of-fid-timestamp-event-payload",
        "kind": "journal",
        "system": "Sol",
        "station": "Abraham Lincoln",
        "entry": { "timestamp": "...", "event": "ColonisationContribution", "...": "..." },
        "state": { "Cargo": {}, "ShipType": "..." }
      }
    ]
  }
  ```
* **Inside ED-Bridge:** The `elite_dangerous` plugin's EDMC source checks that the Commander maps to a registered `elite_dangerous.edmc` target, deduplicates by `event_id`, attaches the batch's `options` (`auto_record`, `auto_post`) to `event.metadata`, feeds the shared Session State Tracker, and publishes the same normalized `ed.journal.*` events as the journal watcher. Routes and the optional `raven_colonial.recorder` sink honor those flags (the server config acts as the ceiling—a player can pause recording or posting at any time, and can only enable recording if the server allows it). Downstream routes behave the same whichever source produced the event.
* **Distribution:** Released as a zip of the `EDBridge/` folder (`load.py`, helper modules, `README.md`, `LICENSE`, no `__pycache__`) through GitHub Releases. Players unzip it into EDMC's plugins folder and can disable it by renaming the folder to `EDBridge.disabled`.

### 5.4 Discord Plugin (`plugins/discord/`) — Webhooks v1
* **Default Permissions:** `state.read`, `state.write`.
* **Destination Type:** `discord.webhook` (supports multiple named destination instances for different channels).
* **Embed Mapper (`embeds.py`):**
  * Converts generic `OutboundMessage` → Discord Webhook JSON payload (`embeds`, optional `username`, `avatar_url`).
  * Automatically enforces Discord embed limits (title ≤ 256, description ≤ 4096, ≤ 25 fields, field value ≤ 1024, total ≤ 6000 chars) with clean truncation instead of HTTP 400 failures.
* **Webhook Sink (`webhook.py`):**
  * `post_mode: create` → `POST {webhook_url}?wait=true`.
  * `post_mode: update_or_create` → looks up `(destination_id, update_key)` in SQLite `posted_messages`; if present, sends `PATCH {webhook_url}/messages/{message_id}`; if missing or `404 Not Found` (deleted in Discord), falls back to `POST ?wait=true` and saves the new `message_id`.
  * Respects Discord rate-limit headers (`X-RateLimit-Remaining`, `X-RateLimit-Reset-After`, `429 Retry-After`) and retries transient `5xx` errors safely.
  * Ignores `OutboundMessage.actions`. Plain webhooks can't carry interactive buttons, because Discord only delivers button clicks to the app that owns the message.
* **Planned v2 destination, `discord.app`:** Sends through the bot token (`POST /channels/{channel_id}/messages`, `PATCH` to edit). It renders `actions` as buttons and can use Components V2 layouts. It shares `embeds.py` with the webhook sink and stores message IDs in the same `posted_messages` table, so a route can move from `discord.webhook` to `discord.app` by changing only its destination.

---

## 6. Key Sequence Flows

### Flow A: Event-Driven Delivery (Local Journal → Enrich → Debounce → Discord)
```mermaid
sequenceDiagram
    participant J as ED Journal Plugin
    participant B as Core EventBus
    participant S as Route Scheduler
    participant RC as Raven Colonial Enricher
    participant D as Discord Webhook Sink

    J->>B: Publish ed.journal.ColonisationContribution
    B->>S: Route matches (event_driven, debounce=15s)
    S->>S: Buffer event & start/reset 15s Core oneshot timer
    Note over S: Quiet window elapses
    S->>RC: Enrich via GET /api/System/{id64}/{marketId} + /stats
    RC-->>S: Enriched InternalEvent(s)
    S->>S: Format -> OutboundMessage
    S->>D: POST Webhook Embed
    D-->>S: DeliveryReceipt (message_id)
```

### Flow B: Permissioned Timer Pull Cycle (Raven Colonial Batch Poll → Live Status Board)
```mermaid
sequenceDiagram
    participant T as Core Timer Service
    participant RC as Raven Colonial Poller
    participant DB as SQLite State
    participant B as Core EventBus
    participant D as Discord Webhook Sink

    T->>RC: Fire spawned interval timer (every 60s)
    RC->>RC: POST /api/project/poll [buildId1, buildId2]
    RC->>DB: Compare returned timestamps vs last_seen
    alt Timestamp changed
        RC->>RC: GET /api/project/{id} & /stats
        RC->>DB: Save updated timestamp & snapshot
        RC->>B: Emit ravencolonial.project.updated
        B->>D: Filter -> Format -> PATCH live status embed
    else No changes
        RC-->>T: Complete (no-op)
    end
```

### Flow C: Manual Trigger (Web Button Click or CLI)
```mermaid
sequenceDiagram
    participant U as User (Web UI Button / CLI)
    participant H as HTTP Control Interface
    participant A as BridgeApp Facade
    participant S as Route Scheduler
    participant RC as Raven Colonial Poller
    participant D as Discord Webhook Sink

    U->>H: POST /api/v1/routes/status_board/trigger (force=true)
    H->>A: trigger_route("status_board", force=True)
    A->>S: Execute route immediately (bypass only_if_changed)
    S->>RC: Poll registered targets (force=True)
    RC-->>S: Fresh project snapshots
    S->>S: Format -> OutboundMessage
    S->>D: PATCH / POST Discord Embed
    D-->>A: DeliveryReceipt
    A-->>H: ExecutionResult (JSON)
    H-->>U: Updated status & confirmation
```

---

## 7. Example Configuration (`config.example.yaml`)

```yaml
app:
  name: "ed-bridge"
  database_path: "data/edbridge.db"
  log_level: "INFO"

interfaces:
  http:
    enabled: true
    host: "127.0.0.1"
    port: 8765
    ui_enabled: true               # Serves one-click Web Button Control UI at /
    api_token: "${EDBRIDGE_API_TOKEN:-}"

plugins:
  elite_dangerous:
    enabled: true
    permissions: [timer.spawn, event.publish, state.read, state.write]
    settings:
      weekly_tick_cron: "0 7 * * 4"        # Thursdays 07:00 UTC
      bgs_tick_poll_seconds: 900           # Check BGS tick every 15m (optional)

  raven_colonial:
    enabled: true
    permissions: [timer.spawn, event.publish, state.read, state.write]
    settings:
      base_url: "https://ravencolonial100-awcbdvabgze4c5cq.canadacentral-01.azurewebsites.net"
      api_key: "${RAVEN_COLONIAL_API_KEY}"
      poll_interval_seconds: 60

  discord:
    enabled: true
    permissions: [state.read, state.write]

targets:
  my_edmc:
    plugin: elite_dangerous.edmc
    settings:
      cmdr: "${ED_CMDR_NAME}"
      ingest_token: "${EDBRIDGE_INGEST_TOKEN}"
      events:
        - ColonisationContribution
        - ColonisationConstructionDepot
        - Docked
        - FSDJump

  local_journal:
    plugin: elite_dangerous.journal
    settings:
      path: "C:/Users/Name/Saved Games/Frontier Developments/Elite Dangerous"
      poll_interval_seconds: 2
      start_at_end: true
      events:
        - ColonisationContribution
        - ColonisationConstructionDepot
        - Docked
        - FSDJump

  galaxy_ticks:
    plugin: elite_dangerous.ticks
    settings:
      track_weekly: true
      track_bgs: true

  my_active_builds:
    plugin: raven_colonial.cmdr
    settings:
      cmdr: "${ED_CMDR_NAME}"

  priority_coriolis:
    plugin: raven_colonial.project
    settings:
      build_id: "your-build-guid-here"

destinations:
  colonisation_feed:
    plugin: discord.webhook
    settings:
      webhook_url: "${DISCORD_WEBHOOK_URL}"
      username: "ED-Bridge"

  # Optional: auto-record deliveries back to Raven Colonial.
  # Leave disabled if you already run SrvSurvey or EDMC-Ravencolonial!
  raven_colonial_sync:
    plugin: raven_colonial.recorder
    enabled: false

routes:
  live_deliveries:
    mode: event_driven
    debounce_seconds: 15
    targets: [my_edmc, local_journal]
    filters:
      event_types: ["ed.journal.ColonisationContribution"]
    enrichers: [raven_colonial]
    formatter: raven_colonial.delivery
    destinations: [colonisation_feed]
    post_mode: create

  live_status_board:
    mode: event_driven
    targets: [my_active_builds, priority_coriolis]
    filters:
      event_types: ["ravencolonial.project.updated", "ravencolonial.project.completed"]
    formatter: raven_colonial.status
    destinations: [colonisation_feed]
    post_mode: update_or_create
    update_key: "status:{target_id}"

  hourly_summary:
    mode: timed
    action: poll
    cron: "0 * * * *"
    only_if_changed: true
    targets: [my_active_builds]
    formatter: raven_colonial.digest
    destinations: [colonisation_feed]
    post_mode: create

  weekly_tick_recap:
    mode: event_driven
    targets: [galaxy_ticks]
    filters:
      event_types: ["ed.tick.weekly"]
    poll_targets: [my_active_builds]
    formatter: raven_colonial.digest
    destinations: [colonisation_feed]
    post_mode: create
```

---

## 8. Project Layout

```text
f:\EDBridge\
├── pyproject.toml
├── .env.example
├── .gitignore
├── config.example.yaml
├── docs/
│   └── architecture.md
├── src/
│   └── edbridge/
│       ├── __init__.py
│       ├── core/
│       │   ├── app.py           # BridgeApp Control Facade
│       │   ├── bus.py           # Async EventBus
│       │   ├── config.py        # YAML + .env loader + Pydantic config models
│       │   ├── events.py        # InternalEvent, OutboundMessage, ExecutionResult
│       │   ├── interfaces.py    # Plugin ABCs (Source, Poller, Enricher, Filter, Formatter, Sink)
│       │   ├── permissions.py   # Permission enum, Scoped Contexts, PermissionDeniedError
│       │   ├── pipeline.py      # Filter -> Enrich -> Format -> Post executor
│       │   ├── registry.py      # Plugin discovery (built-in + entry_points)
│       │   ├── scheduler.py     # Event-driven (debounce), Timed (poll/digest), Manual triggers
│       │   ├── state.py         # SQLite persistence (checkpoints, buffers, messages, history)
│       │   ├── targets.py       # Target model & TargetRegistry
│       │   └── timers.py        # Core TimerService (permissioned cron/interval/oneshot spawns)
│       ├── interfaces/
│       │   ├── cli/             # CLI commands (`run`, `trigger`, `status`, `check`, `validate`)
│       │   └── http/            # aiohttp REST Control API + lightweight Web Button Control UI
│       └── plugins/
│           ├── elite_dangerous/ # Journal watcher, session state, BGS & Weekly tick tracker
│           ├── raven_colonial/  # API client, batch poller, context enricher, formatters
│           └── discord/         # Webhook sink (POST/PATCH, rate limits) + Embed mapper
├── edmc_plugin/
│   └── EDBridge/                # EDMC companion plugin (installed into EDMC's plugins folder)
│       ├── load.py              # VERSION, EDMC hooks, prefs tab, status label
│       ├── edbridge_sender.py   # Worker thread: batching, timeout_session POSTs, backoff
│       ├── edbridge_spool.py    # sqlite3 on-disk spool for offline replay
│       └── README.md
└── tests/
    ├── core/
    ├── interfaces/
    └── plugins/
```

---

## 9. Implementation Phases

1. **Phase 1 — Foundation:** `pyproject.toml`, dependency setup (`aiohttp`, `pydantic`, `pyyaml`, `python-dotenv`, `croniter`, `aiosqlite`, `pytest`, `pytest-asyncio`), data models, config/env loader, permissions, and SQLite state store.
2. **Phase 2 — Core Engine:** `EventBus`, permissioned `TimerService`, `TargetRegistry`, `PluginRegistry`, `Pipeline`, `Scheduler`, and `BridgeApp` control facade—with full unit tests using mock plugins.
3. **Phase 3 — Access Interfaces:** CLI interface (`edbridge` commands), HTTP Control REST API, and the one-click Web Control UI.
4. **Phase 4 — Plugins:**
   * `discord` Webhook sink + embed renderer + rate-limit tests.
   * `raven_colonial` API client + `rcc-key` auth + batch `/poll` + enricher + formatters.
   * `elite_dangerous` Journal tailer (rollover + checkpoints) + session state + weekly/BGS tick tracker.
5. **Phase 5 — EDMC Companion Plugin:** HTTP ingest endpoint and `elite_dangerous.edmc` source, then the `edmc_plugin/EDBridge` plugin (hooks, sender thread, sqlite3 spool, prefs tab and status label). Verified first with EDMC's `--debug-sender edbridge` webserver, then end-to-end against a live Windows EDMC 5.8+ install.
6. **Phase 6 — Verification & Docs:** End-to-end integration tests, `edbridge validate` / `edbridge check` / `--dry-run` verification, and `README.md`.
7. **v2 — Discord App:** `discord.app` sink (bot-token posting and buttons) plus the Discord App access interface (Gateway connection, slash commands, button-click handling, role-based permissions), with HTTP interactions endpoint support for hosted installs.

---

## 10. Studio UX, Canonical Data Model & Zero-Venv Distribution (v1.1 Release)

### 10.1 Five-Layer Internal Data Representations & Core Traits (`core/schema.py`)
All data flowing through ED-Bridge shares one small vocabulary of **composable Core Traits** (`ActorTrait`, `LocationTrait`, `QuantityTrait`, `InventoryTrait`, `ProgressTrait`, `StatusTrait`, `TickTrait`), wrapped in five purpose-built envelopes:
1. **`SourceRecord`** *(Ingress)* — Raw plugin event/poll output with initial traits, untouched `raw` payload, and `ingest_options` (`auto_record`, `auto_post`).
2. **`BridgeEvent`** *(Canonical, extends `InternalEvent`)* — Normalized, enriched fact with `schema_version`, `type_id`, optional `extends` parent, merged `traits`, typed subtype `data`, and `context`.
3. **`EntityState` & `ReportDataset`** *(Usage)* — `EntityState` holds the latest snapshot of a tracked entity (commander, build, carrier) for dashboards and diffing. `ReportDataset` wraps 1..N events with `count`, `window_start`/`window_end`, and precomputed `aggregates` for report templates.
4. **`SyncMutation`** *(Write-back)* — Typed machine-to-machine mutation (`operation`: `contribute` | `patch` | `complete` | `upsert`, `target_ref`, `payload`, `idempotency_key`) used by recorder sinks like `raven_colonial.recorder` instead of stub chat messages.
5. **`OutboundMessage` → Sink-Native Payload** *(Destination)* — Abstract card rendered privately inside each destination plugin (Discord Embed JSON, future Slack Block Kit, HTML email, plain text).

Plugins register named subtypes (`type_id`, `extends`, guaranteed `traits`, and Pydantic `data` schema) in **`TypeRegistry`**, enabling trait-based filtering (`has_trait: progress`), universal cross-plugin templates, and automatic field discovery in the Report Builder.

### 10.2 Canonical Formatting Markup (`core/markup.py`)
Templates and formatters author portable **CommonMark** markup (parsed via pure-Python `markdown-it-py`, aligned 1:1 with the official **`CommonMark.dtd`** XML schema, with optional XML export and semantic helpers for relative timestamps, spoilers, and progress bars). Each destination renders the AST natively (`discord`, `html` for safe live preview, `plain`, and extensible for `slack`).

### 10.3 Safe Report / Post Templates (`core/templates.py`)
Declarative `ReportTemplate` models support `{{path | filter}}` expressions (`number`, `percent`, `progress_bar`, `top_list`, `datetime`, `relative`, `upper`, `lower`) and batch aggregations (`count`, `sum(...)`) with **no `eval()` or arbitrary code execution**. `POST /api/v1/templates/preview` renders against documented plugin samples or live captured events.

### 10.4 Browser-First Admin & Studio UX (`web/`)
Built with **React + Vite + TypeScript** and compiled into static assets bundled inside `src/edbridge/interfaces/http/static/` (zero Node.js required for end users):
* **First-Run Setup Wizard:** Choose *Local Solo* or *Remote Group Aggregator*, configure optional Admin credentials, Discord webhook, Raven Colonial `rcc-key`, and copy the EDMC ingest token.
* **Dashboard & Group Overview:** Live routes, one-click triggers/dry-run/pause, active timers, run history, and connected commanders' online/location status.
* **Configuration (Schema-Driven):** Dynamic forms generated from each plugin's Pydantic JSON Schema for settings, permission toggles, targets, destinations, and users/roles. Raw secrets are **never** returned to the browser; edits save atomically to `config.yaml` (preserving `${ENV_VAR}` placeholders, writing updated secrets to `.env`) and hot-reload via `BridgeApp.reload()`.
* **Report / Post Builder:** Split-screen Structured Card Builder (Title, Description, reorderable Fields, Color, Footer) with a Markdown formatting toolbar, Live Event Inspector field picker, and instant side-by-side Discord-style preview.
* **Route & Schedule Composer:** Save any template as an **Event-driven** (with debounce), **Scheduled / Timed** (cron/interval, poll vs. digest), or **Manual** post assigned to one or more destination servers.

### 10.5 Local vs. Remote Security & Roles (`core/auth.py`)
* **Local Solo Mode (`127.0.0.1`):** Zero-friction localhost admin; auto-opens the browser on launch.
* **Remote Group Mode (non-loopback):** Requires an Admin account (passwords hashed with stdlib `hashlib.scrypt`), signed `HttpOnly; SameSite=Lax` session cookies, and Bearer tokens for CLI/scripts.
* **Roles:** `admin` (full control), `operator` (templates, routes, triggers), `commander` (own EDMC token, own `auto_record`/`auto_post`, read-only group status).

### 10.6 Zero-Venv Distribution (Windows Primary + Remote Server)
* **Windows Standalone:** PyInstaller `edbridge.exe` + `EDBridge_EDMC.zip` (no Python, Node, or venv required). Auto-bootstraps `config.yaml` on first run and opens `http://127.0.0.1:8765/`.
* **Drop-in Plugins:** `PluginRegistry` also loads `<folder>/plugin.py` from a `plugins/` directory next to `config.yaml` / `edbridge.exe` (or `/data/plugins` in Docker).
* **Remote Server:** `Dockerfile` + `docker-compose.yml` mounting `/data`, plus GitHub Actions CI/release builds.

