# ED-Bridge

An open-source (**MIT**), domain-agnostic, plugin-driven event bridge, scheduler, visual mail-merge report studio, and optional AI orchestrator—launching as a **Pure Core** runtime with universal messaging/HTTP connectors (**Discord Webhooks & Interactive App Bot**, **Slack Incoming Webhooks**, **Gotify**, SMTP, ntfy, Twilio SMS, HTTP JSON) and a built-in **Pack Store** to install official self-contained **Bridge Packs** like **Elite Dangerous** (`edbridge-elite`) or **DevOps** (`edbridge-devops`) in one click.

Core (`src/edbridge/plugins/`), Web Studio, and the optional AI subsystem have **zero domain- or destination-specific hardcoding**: domain plugins, UI vocabulary overrides, sandboxed Studio tabs, client companions, and domain AI skills live in independently installable and updatable **Bridge Packs (v1.0)** and manifest-validated plugins.

* **[User Guide: Installation, Plugins & Report Editor](docs/user_guide.md)**
* [Architecture Specification (v3.0)](docs/architecture.md)
* [Bridge Pack Format Specification (v1.0)](docs/pack_format.md) · [Pack Schema](schemas/bridge-pack-v1.0.json) · [Pack Catalog Index Schema](schemas/pack-index-v1.0.json)
* [Public Plugin SDK (`edbridge.sdk` v1.0)](docs/plugin_sdk.md)
* [AI Assistant, Orchestrator & Skills Library Guide](docs/ai_orchestrator.md)
* [Changelog](CHANGELOG.md)

---

## Key Features

* **Published Bridge Pack Format (v1.0), Signed Catalogs & One-Click Manager:** Bundle server-side plugins, CSP-sandboxed Studio UI tabs, authorized AI skills (`SKILL.md`), immutable client companion downloads, separate per-member provisioning templates, event schemas, starter recipes, and UI branding/vocabulary overrides into one Ed25519-signable package (PEP 621 wheel or portable `.ebpack` archive). Upload archives, browse signed static `pack-index.json` catalogs, enforce `min_core_version` compatibility, install from URL (SSRF + SHA-256 + Ed25519 verified), roll back upgraded directory packs in one click, uninstall, and import starter recipes directly in **Web Studio → Packs & Clients** or via CLI (`edbridge install-pack`, `edbridge rollback-pack`, `edbridge apply-recipe`). See [`packages/edbridge-elite/`](packages/edbridge-elite/) and [`packages/edbridge-devops/`](packages/edbridge-devops/).
* **Discord Webhooks & Interactive App Bot (`discord.webhook`, `discord.app`, `interfaces/discord_app/`):** Post and PATCH-update embeds with interactive Action Row buttons (`OutboundMessage.actions`) authored visually in the Report Builder, handle `/edbridge status|routes|trigger|timers` slash commands and button clicks over outbound Gateway WebSocket (with deferred ephemeral ACKs and zero inbound ports) or Ed25519-verified `POST /discord/interactions`, configured via **Configuration → Discord Bot** with live hot-reloaded Discord role → route RBAC.
* **Browser-First, Domain-Adaptive Web Studio (Real-Time SSE):** Configure plugins, permissions, targets, destinations, workspaces/campaigns, trusted keys, packs, and users in your browser—no hand-editing YAML required. **Dashboard** and **Raw Event Inspector** subscribe to the authenticated live SSE stream (`GET /api/v1/stream`, with role-scoped payload redaction and automatic polling fallback) for instant updates. Active Bridge Packs layer branding and terminology (`Workspace` → `Campaign`, `Member` → `Commander`) cleanly over neutral Core defaults, while instance admins always have final override priority.
* **Pluggable Mail-Merge Report & Post Builder:** Split-screen visual CommonMark editor (lazy-loaded **TipTap** ProseMirror with atomic `{{field}}` pills, **Lite**, **Markdown**, and CSP-sandboxed plugin editors via `StudioEditorSpec`), safe `{{path | filter}}` expressions (no `eval()`), destination-aware format sizing & limit gauges (`DestinationFormatSpec`), and live platform-accurate previews.
* **Optional Local & Account-Based AI Orchestrator (`src/edbridge/ai/`):** Disabled by default (`ai.enabled: false`). Attach a local model (**Ollama**, **LM Studio**, **vLLM**, **llama.cpp**) or account-based cloud model (**Google Gemini**, **OpenAI**, **Anthropic**, **OpenRouter**) in `assistant`, `orchestrator_confirm` (one-click Pending Proposals), or `orchestrator_auto` mode—backed by an internal `SKILL.md` **Skills Library** that cryptographically authorized plugins and Bridge Packs can extend.
* **Three Execution Modes & Outbox-First Delivery Pipeline:** **Event-driven** (immediate or debounced), **Timed** (cron/interval polls or digests via permissioned Core timer spawns), and **Manual** (Web Studio, CLI, HTTP API, or approved AI proposal), backed by an **outbox-first, single-sender** SQLite delivery pipeline with `update_or_create` coalescing, durable `Retry-After` rate-limit deadlines, dead-letter retries, and explicit operator reconciliation for `uncertain` transport outcomes.
* **Distributed Security & Isolation:** Run plugins `in_process`, in secret-scrubbed OS `subprocess` workers (HMAC JSON-RPC 2.0 over stdio), or as `remote` HTTP microservices (`edbridge serve-plugin` with mutual Standard Webhooks v1 signing). Includes `scrypt` sessions, workspace/campaign-scoped RBAC (`admin` / `operator` / `member`), mode-aware SSRF protection (`app.network`), RFC 8032 Ed25519 publisher signing, HKDF + HMAC-SHA256 EventBus signing, and CNCF CloudEvents 1.0 ingress.
* **Zero-Venv Distribution:** Run as a standalone Windows executable (`edbridge.exe`), a Docker container, or from source (`edbridge` / `python -m edbridge`).
* **WAL-Safe Backup, Restore & Scrubbed Diagnostics (`core/backup.py`):** Export live WAL-safe SQLite + `config.yaml` archives (`.env` excluded by default, opt-in `--include-env` via CLI only) with SHA-256 manifests and `PRAGMA integrity_check` verification, or export secret-scrubbed JSON diagnostics bundles from **Configuration → Security & Network** or CLI (`edbridge backup`, `edbridge restore`, `edbridge diagnostics`).

---

## Web Studio at a Glance

| First-Run Guided Pack Store (Pure Core) | Live Dashboard & Route Controls |
| :---: | :---: |
| ![Welcome — Choose Your Bridge Packs Onboarding](docs/images/studio-pack-onboarding.png) | ![ED-Bridge Web Studio Dashboard](docs/images/studio-dashboard.png) |
| **Visual Mail-Merge Report & Post Builder** | **Bridge Packs & Signed Official Catalog** |
| ![Visual Report & Post Builder with Live Discord Preview](docs/images/studio-report-builder.png) | ![Bridge Packs & Official Catalog Browser](docs/images/studio-packs-catalog.png) |
| **Discord Interactive Bot & Role RBAC** | |
| ![Discord Bot Gateway & RBAC Configuration](docs/images/studio-discord-bot.png) | |

---

## Option 1 — Standalone Windows Release (No Python / No venv)
1. Download `EDBridge-win64.zip` from **GitHub Releases** and unzip it anywhere (e.g. `C:\EDBridge`).
2. Double-click **`edbridge.exe`**.
   * On first run, it launches **Pure Core**, creates a starter `config.yaml` bound to loopback (`127.0.0.1:8765`) in `local` mode, and opens **http://127.0.0.1:8765/** directly in ED-Bridge Studio (no login prompt on localhost).
   * When no Bridge Packs are installed yet, Studio presents a guided **Welcome — Choose Your Bridge Packs** screen where you can explicitly opt into trusting the official Ed25519 publisher key, install packs (such as `elite_dangerous` or `devops_ops`) in one click, upload a local `.ebpack`, or click **Skip — Use Core Only**.
   * Configure plugins, packs, updates, reports, and schedules directly in the Studio—no hand-assembling pack folders or editing YAML required. If you later switch to multi-user/remote mode, open **Configuration → Security & Users** to enable `remote` mode and create an admin account.
3. You can also drop community plugins into `plugins/<name>/plugin.py` or Bridge Packs (`.ebpack` or unpacked folders) into `packs/` next to `edbridge.exe`.

## Option 2 — Docker (Remote / Multi-User Server)
```bash
Copy-Item .env.example .env   # or: cp .env.example .env
# On Linux hosts, pre-create ./data owned by the non-root container user (UID/GID 1000):
mkdir -p ./data && sudo chown -R 1000:1000 ./data
# Set a one-time EDBRIDGE_SETUP_TOKEN (for browser wizard onboarding) or EDBRIDGE_API_TOKEN (for API Bearer auth) in .env, then:
docker compose pull && docker compose up -d
# (Or build from local source with: docker compose up -d --build)
```
Prebuilt multi-architecture (`linux/amd64` and `linux/arm64`) **Pure Core** images are published to **`ghcr.io/10-bones/edbridge`** on every release tag (`latest`, `vX.Y.Z`, `X.Y`, `X`) with built-in container health checks (`/api/v1/auth/status`), SBOM, and provenance attestations. The container runs as non-root UID/GID `1000:1000`, defaults to `EDBRIDGE_AUTH_MODE=remote`, and publishes `127.0.0.1:8765:8765` on the host. On first run, open **http://127.0.0.1:8765/** and enter `EDBRIDGE_SETUP_TOKEN` in the **Bootstrap Setup Token** field (sent as `X-EDBridge-Setup-Token`) along with your new Admin username and password; after signing in, Web Studio opens **Welcome — Choose Your Bridge Packs** so you can install packs directly into `./data/packs/` (or skip to Pure Core). For headless/API clients, authenticate with `EDBRIDGE_API_TOKEN` via `Authorization: Bearer <token>`. You may remove `EDBRIDGE_SETUP_TOKEN` from `.env` after initial setup. All persistent data (`config.yaml`, `edbridge.db`, `.env`, `plugins/`, and `packs/`) is stored in `./data`. When exposing publicly, place ED-Bridge behind an HTTPS reverse proxy (Caddy, Nginx, or Cloudflare Tunnel) and add the proxy IP/CIDR to `interfaces.http.trusted_proxies` (remote mode also activates outbound SSRF protection automatically).

## Option 3 — From Source (Developers)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Optional: build the full React Web Studio (otherwise a lightweight fallback UI is served)
cd web && npm install && npm run build && cd ..

# Launch Pure Core (install packs from the guided Pack Store UI or `edbridge install-pack`)
edbridge run --open

# Or pre-install a pack as an editable Python package during development:
# pip install --no-deps -e packages/edbridge-elite
```

> **Upgrading from v2.x to v3.0.0?** Core now ships Pure Core by default and `edbridge-elite.ebpack` (`v0.3.0+`) is 100% self-contained. Keep your existing `config.yaml`, `.env`, `edbridge.db`, `plugins/`, and `packs/`, then install or upgrade `elite_dangerous` via **Web Studio → Packs & Clients** or `edbridge install-pack elite_dangerous --trust-official-key` (any legacy unpacked `packs/elite_dangerous/` folder upgrades atomically to `.ebpack`). See [docs/user_guide.md](docs/user_guide.md#15-upgrading-from-v2x-to-v300).

---

## Using Plugins, Bridge Packs & the Visual Report Editor

> See the complete step-by-step walkthrough in **[docs/user_guide.md](docs/user_guide.md)**.

### Plugins & Bridge Packs
1. **Guided First-Run Pack Store & Post-Install Quick Setup:** On a fresh Pure Core install, Web Studio opens **Welcome — Choose Your Bridge Packs**, allowing admins to explicitly opt into pinning the bundled official Ed25519 key (`ed25519:69396da87dc35bc0`, zero implicit trust by default), pick packs to install in one click, or skip straight to Core-only connectors. Immediately after installing a pack (during onboarding or anytime from **Packs & Clients → Quick Setup**), **Guided Quick Setup** lets you save plugin credentials to `.env`, import starter recipes (auto-binding newly created destinations), and download personal client companion configs with an active ingest token in one atomic step.
2. **Install & Update Packs (and Opt-In Update Badges):** Open **Web Studio → Packs & Clients** to upload a `.ebpack` archive, install from an HTTPS URL, browse the pre-configured official signed catalog (`https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json`, editable or clearable for air-gapped hosts under **Configuration → Security & Network**), or click **Check Updates** to check both Core releases and installed packs. Admins can optionally opt into periodic background update checks (`app.update_check_enabled: true`, **OFF by default** for zero phone-home) under **Configuration → Security & Network** to display sidebar update badges when newer Core or signed Pack versions are published.
3. **Import Starter Recipes & Configure Plugins:** Click **Quick Setup** or **Preview & Import** on any pack's starter recipes to create ready-to-use templates and routes, then manage individual plugins, permissions, Data Sources, Destinations, and Discord Bot settings under **Configuration**.

### Visual Mail-Merge Report & Post Builder
1. Open **Report Builder** in Web Studio and pick an editor mode: **Visual (TipTap)** *(default, with atomic `{{field}}` pills)*, **Visual (Lite)**, **Markdown**, or a plugin-provided sandboxed editor.
2. Select an **Event Type** and **Target Destination** — live `DestinationFormatSpec` gauges track character and field limits automatically (Discord embeds, email, SMS, push).
3. Insert dynamic fields via **Pinned Field Chips**, the **Raw Data Explorer**, or visual **Block Builders** (`#each` loops/tables, `#if`/`else` conditions, `sum`/`count`/`avg` aggregates, plus filters like `| number`, `| percent`, `| progress_bar:12`, `| top_list:6`, `| relative`).
4. Set **Post Mode** (`create` for new posts or `update_or_create` + **Update Key** for live PATCH edits), add optional **Interactive Action Buttons** (`discord.app` destinations), verify the **Live Preview**, click **Save Template**, and attach the template to a route under **Routes & Schedules**.

---

## Developer CLI Highlights

```bash
# Bridge Packs (v1.0) — install by catalog ID, URL, or local .ebpack, and check/apply updates
edbridge install-pack elite_dangerous --trust-official-key
edbridge update-packs --check
edbridge update-packs
edbridge rollback-pack elite_dangerous
edbridge new-pack my_domain
edbridge verify-pack packs/my_domain
edbridge sign-pack packs/my_domain --key keys/pub.key.pem --publisher "MyOrg"
edbridge build-pack packs/my_domain
edbridge install-pack dist/my_domain-0.1.0.ebpack
edbridge install-pack https://example.org/releases/my_domain.ebpack --sha256 <64-hex>
edbridge apply-recipe my_domain starter --destination discord_main
edbridge export-schema --kind pack-index
edbridge packs

# Pure Core mode (skips pip-installed entry-point packs while still discovering ./packs/)
edbridge run --core-only --open

# Standalone Plugins & Remote Microservice Host
edbridge new-plugin weather_alerts --kind source
edbridge verify-plugin plugins/weather_alerts/plugin.py --strict
edbridge serve-plugin plugins/weather_alerts/plugin.py --port 8770 --secret "whsec_..."

# Optional AI Assistant & Skills Library
edbridge ai status
edbridge ai check
edbridge ai skills
edbridge ai ask "Check system status and dead-letter deliveries"

# Operations: Official Key Trust, WAL-Safe Backup/Restore & Diagnostics
edbridge trust-key --official
edbridge backup --out edbridge-backup.zip          # excludes .env by default (use --include-env to opt in)
edbridge restore edbridge-backup.zip --inspect-only
edbridge restore edbridge-backup.zip --force
edbridge diagnostics --out diagnostics.json        # secret-scrubbed JSON bundle
```

---

## Installing the EDMC Companion Plugin
Download the immutable `EDBridge.zip` companion and generate your personal `edbridge_config.json` directly from **Web Studio → Bridge Packs** (or see [edmc_plugin/EDBridge/README.md](edmc_plugin/EDBridge/README.md)):
1. Extract `EDBridge.zip` into `%LOCALAPPDATA%\EDMarketConnector\plugins\EDBridge`.
2. Restart EDMC, open **File → Settings → EDBridge**, paste your ED-Bridge URL and ingest token (or drop your generated `edbridge_config.json`), and click **Test Connection**.

> **Duplicate-Recorder Warning:** `raven_colonial.recorder` is **disabled by default** in both ED-Bridge and the EDMC plugin. Leave it **OFF** if you already use **SrvSurvey** or **EDMC-Ravencolonial**, or deliveries may be credited twice.

## Building Releases Locally
```powershell
# 1. Build Web Studio frontend
cd web && npm install && npm run build && cd ..

# 2. Build Pure Core Windows standalone zip (dist/EDBridge-win64.zip)
pip install pyinstaller
python scripts/build_windows.py

# 3. Optional: package standalone EDMC companion zip (EDBridge.zip)
python scripts/package_edmc.py
```

## License
Released under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md) to get involved.
