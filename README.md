# ED-Bridge

An abstract, plugin-driven event bridge and scheduler designed for **Elite Dangerous**, **Raven Colonial**, and **Discord (Webhooks)**. The core runtime is completely game- and destination-agnostic; domain logic lives in plugins, and control surfaces (CLI, HTTP API, Web Button UI) are cleanly separated into access interfaces.

See [docs/architecture.md](docs/architecture.md) for the complete architecture specification.

## Key Features
* **Three-Layer Architecture:** `core/` (engine), `plugins/` (domain adapters), and `interfaces/` (CLI, HTTP REST API, Web Button Control UI).
* **Permissioned Core Timer Spawns:** Any permissioned plugin can request `cron`, `interval`, or `oneshot` timers from Core—with overlap protection, live inspection, and automatic cleanup on shutdown.
* **Three Execution Modes:**
  * **Event-driven:** Immediate or debounced/coalesced dispatch.
  * **Timed:** Cron or interval pull cycles (`only_if_changed`) and batched event digests.
  * **Manual:** One-click Web UI buttons (`Trigger Now` / `Dry Run`), CLI `edbridge trigger`, or HTTP API `POST /api/v1/routes/{id}/trigger`.
* **Built-in Plugins:**
  * `elite_dangerous`: EDMC realtime ingest (`elite_dangerous.edmc`), local `Journal.*.log` fallback watcher (rollover + SQLite checkpoints), session state tracker, and weekly/BGS tick tracker.
  * `raven_colonial`: Batch change-detection poller (`POST /api/project/poll`), `rcc-key` auth, targets (`project`, `system`, `cmdr`, `chain`, `fc`), context enricher, formatters (`delivery`, `status`, `digest`), and an **opt-in** auto-recorder sink (disabled by default).
  * `discord`: Generic Webhook sink (`POST ?wait=true` and `PATCH /messages/{id}` for live-updating status embeds) with rate-limit (`429`) and embed-limit handling.
* **EDMC Companion Plugin (`edmc_plugin/EDBridge/`):** Streams realtime in-game progress from **EDMarketConnector 5.8.0+** with a durable `sqlite3` offline spool, per-session `Auto-record` / `Auto-post` toggles, and optional local auto-start.

## Quick Start (Windows / Python 3.11+)

```powershell
# 1. Create and activate the virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install ED-Bridge (with dev tools for testing)
pip install -e ".[dev]"

# 3. Copy sample environment and config files
Copy-Item .env.example .env
Copy-Item config.example.yaml config.yaml
```

Edit `.env` and fill in your secrets (never commit `.env` or `config.yaml`):
* `ED_CMDR_NAME` — Your Commander name.
* `RAVEN_COLONIAL_API_KEY` — Your `rcc-key` from `https://ravencolonial.com/user` (optional for public projects, required for authenticated endpoints/recording).
* `DISCORD_WEBHOOK_URL` — Webhook URL from your Discord channel settings.
* `EDBRIDGE_INGEST_TOKEN` — Any random secret string shared with the EDMC companion plugin.

### Validate & Run
```powershell
edbridge validate --config config.yaml
edbridge plugins --config config.yaml
edbridge check --config config.yaml
edbridge run --config config.yaml
```

Once running, open **http://127.0.0.1:8765/** in your browser for the one-click **Web Button Control UI** (trigger routes, preview dry runs, inspect active timers, pause/resume routes, and view run history).

### Manual CLI Commands
```powershell
edbridge trigger live_status_board --dry-run
edbridge trigger live_status_board --remote http://127.0.0.1:8765
edbridge status
edbridge timers
edbridge history --limit 20
```

## Installing the EDMC Companion Plugin
See [edmc_plugin/EDBridge/README.md](edmc_plugin/EDBridge/README.md) for full details.

To package a clean zip for distribution:
```powershell
python scripts/package_edmc.py
```

> **Duplicate-Recorder Warning:** `raven_colonial.recorder` is **disabled by default** in both `config.example.yaml` and the EDMC plugin preferences. Leave it **OFF** if you already use **SrvSurvey** or **EDMC-Ravencolonial**, or your deliveries may be recorded twice.

## Development & Tests
```powershell
pytest -v
ruff check src tests
```
