# ED-Bridge

An open-source (**MIT**), abstract, plugin-driven event bridge, scheduler, and visual report studio—starting with **Elite Dangerous**, **Raven Colonial**, and **Discord (Webhooks)**.

The core runtime is completely game- and destination-agnostic: domain logic lives in manifest-validated plugins, control surfaces (CLI, HTTP API, browser Web Studio) are separated into access interfaces, and every plugin communicates through composable **Core Traits** and **CommonMark** markup.

See [docs/architecture.md](docs/architecture.md) for the complete architecture and [docs/plugin_sdk.md](docs/plugin_sdk.md) for the **Public Plugin SDK (`edbridge.sdk` v1.0)** specification and conformance verifier.

## Key Features
* **Browser-First, Plugin-Driven Web Studio:** Configure plugins, permissions, targets, destinations, campaigns, and users in your browser—no hand-editing YAML required. Domain-specific Studio tabs, setup wizard fields, target helpers, and starter presets are declared by plugins via `PluginManifest.studio`, keeping the core Studio 100% domain-agnostic.
* **Rich Mail-Merge Report & Post Builder:** WYSIWYG CommonMark editor with inline merge-field pills (from documented plugin samples, live polled sources, or staged multi-source payloads), safe `{{path | filter}}` expressions (no `eval()`), destination-aware format sizing & limit indicators (`DestinationFormatSpec`), and live platform-accurate previews (Discord Embed, Email HTML, Push, SMS, JSON).
* **Three Execution Modes:** **Event-driven** (immediate or debounced), **Timed** (cron/interval pull cycles or batched digests via permissioned Core timer spawns), and **Manual** (one-click Web UI buttons, CLI, or HTTP API).
* **Distributed Security & Trust:** `scrypt` password hashing, `HttpOnly` sessions, campaign-scoped RBAC (`admin` / `operator` / `commander`), same-origin CSRF protection, configurable outbound SSRF/network policy (`app.network`), reverse-proxy `trusted_proxies`, RFC 8032 Ed25519 publisher plugin signing, HKDF + HMAC-SHA256 EventBus signing, CNCF CloudEvents 1.0, and Standard Webhooks v1 (`whsec_`).
* **Manifest & Registration-Time Alignment:** Every plugin declares a `PluginManifest` (metadata, license, required/optional permissions, capabilities, `DestinationFormatSpec`, and optional `studio` UI descriptors) verified before `initialize()`/`register()`.
* **Zero-Venv Distribution:** Run as a standalone Windows executable (`edbridge.exe`), a Docker container, or from source (`edbridge` / `python -m edbridge`). Supports drop-in third-party plugins in `plugins/` and installable PEP 621 packages via `edbridge new-plugin`.
* **EDMC Companion Plugin (`edmc_plugin/EDBridge/`):** Streams realtime gameplay from **EDMarketConnector 5.8.0+** with a `sqlite3` offline spool, per-session **Auto-record** / **Auto-post** toggles, and optional local auto-start.

---

## Option 1 — Standalone Windows Release (No Python / No venv)
1. Download `EDBridge-win64.zip` from **GitHub Releases** and unzip it anywhere (e.g. `C:\EDBridge`).
2. Double-click **`edbridge.exe`**.
   * On first run, it creates a starter `config.yaml` and automatically opens **http://127.0.0.1:8765/** in your browser.
   * Follow the **First-Run Setup Wizard** (Local Solo or Remote Group mode), then configure plugins, build reports, and schedule posts from the Studio.
3. To add community plugins, drop their folder (`<name>/plugin.py`) into the `plugins/` folder next to `edbridge.exe`.

## Option 2 — Docker (Remote / Squadron Group Server)
```bash
Copy-Item .env.example .env   # or: cp .env.example .env
# Edit .env with your secrets, then:
docker compose up -d
```
All persistent data (`config.yaml`, `edbridge.db`, `.env`, and drop-in `plugins/`) is stored in `./data`. When exposing publicly, place ED-Bridge behind a reverse proxy with HTTPS (Caddy, Nginx, or Cloudflare Tunnel), add the proxy's IP to `interfaces.http.trusted_proxies`, and set `auth_mode: remote` in the Setup Wizard (which also activates remote outbound SSRF protection automatically).

## Option 3 — From Source (Developers)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Optional: build the full React Web Studio (otherwise a lightweight fallback UI is served)
cd web && npm install && npm run build && cd ..

edbridge run --open
```

---

## Installing the EDMC Companion Plugin
See [edmc_plugin/EDBridge/README.md](edmc_plugin/EDBridge/README.md) for full details.
1. Extract `EDBridge_EDMC.zip` (included in releases, or built via `python scripts/package_edmc.py`) into `%LOCALAPPDATA%\EDMarketConnector\plugins\EDBridge`.
2. Restart EDMC, open **File → Settings → EDBridge**, paste your ED-Bridge URL and ingest token, and click **Test Connection**.

> **Duplicate-Recorder Warning:** `raven_colonial.recorder` is **disabled by default** in both ED-Bridge and the EDMC plugin. Leave it **OFF** if you already use **SrvSurvey** or **EDMC-Ravencolonial**, or deliveries may be credited twice.

## Building Releases Locally
```powershell
# 1. Build Web Studio frontend
cd web && npm install && npm run build && cd ..

# 2. Build Windows standalone zip (dist/EDBridge-win64.zip) + EDBridge.zip
pip install pyinstaller
python scripts/build_windows.py
```

## License
Released under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md) to get involved.
