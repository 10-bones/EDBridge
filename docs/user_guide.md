# ED-Bridge User Guide: Installation, Plugins & Report Editor

This guide walks through installing **ED-Bridge**, connecting plugins and **Bridge Packs**, and designing live-updating cards and digests in the **Visual Report & Post Builder**.

- [1. Installation](#1-installation)
  - [Windows Standalone (`EDBridge-win64.zip`)](#11-windows-standalone-no-python-required)
  - [Docker (Remote / Multi-User Server)](#12-docker-remote--multi-user-server)
  - [From Source (Python 3.11+)](#13-from-source-python-311)
  - [EDMC Desktop Companion Plugin (`EDBridge.zip`)](#14-edmc-desktop-companion-plugin)
  - [Upgrading from v2.x to v3.0.0](#15-upgrading-from-v2x-to-v300)
- [2. First-Run Setup & Dashboard](#2-first-run-setup--dashboard)
- [3. Installing & Using Plugins and Bridge Packs](#3-installing--using-plugins-and-bridge-packs)
  - [Built-In Connectors vs. Bridge Packs](#31-built-in-connectors-vs-bridge-packs)
  - [Trusting the Official Publisher Key](#32-trusting-the-official-publisher-key)
  - [Installing Bridge Packs (Upload, URL, or Signed Catalog)](#33-installing-bridge-packs-upload-url-or-signed-catalog)
  - [Applying Starter Recipes & Companion Downloads](#34-applying-starter-recipes--companion-downloads)
  - [Configuring Standalone, Drop-In, Subprocess & Remote Plugins](#35-configuring-standalone-drop-in-subprocess--remote-plugins)
  - [Setting Up the Discord Interactive Bot](#36-setting-up-the-discord-interactive-bot)
- [4. Using the Visual Report & Post Builder (Editor)](#4-using-the-visual-report--post-builder-editor)
  - [Choosing an Editor Mode](#41-choosing-an-editor-mode)
  - [Selecting Data Source, Destination & Format Gauges](#42-selecting-data-source-destination--format-gauges)
  - [Inserting Dynamic Fields, Chips & Block Builders](#43-inserting-dynamic-fields-chips--block-builders)
  - [Template Expressions & Filter Reference](#44-template-expressions--filter-reference)
  - [Post Mode (`create` vs `update_or_create`) & Batch Mode](#45-post-mode-create-vs-update_or_create--batch-mode)
  - [Interactive Action Buttons (`discord.app`)](#46-interactive-action-buttons-discordapp)
  - [Live Preview, Saving & Wiring to a Route](#47-live-preview-saving--wiring-to-a-route)
- [5. Backup, Restore & Scrubbed Diagnostics](#5-backup-restore--scrubbed-diagnostics)

---

## 1. Installation

### 1.1 Windows Standalone (No Python Required)

1. Open the [latest GitHub Release](https://github.com/10-bones/EDBridge/releases/latest) and download **`EDBridge-win64.zip`** (plus **`SHA256SUMS.txt`** if you want to verify integrity).
2. *(Optional)* Verify the download checksum in PowerShell:
   ```powershell
   Get-FileHash .\EDBridge-win64.zip -Algorithm SHA256
   Get-Content .\SHA256SUMS.txt
   ```
3. Unzip `EDBridge-win64.zip` into a permanent folder (for example `C:\EDBridge`).
4. Double-click **`edbridge.exe`**.
   - On first launch, ED-Bridge starts in **Pure Core** mode, creates a starter `config.yaml` and SQLite database (`edbridge.db`) in the same folder, binds locally to `http://127.0.0.1:8765`, and opens **Web Studio** in your browser.
   - Local loopback mode (`auth_mode: local`) requires no login prompt on `127.0.0.1`, and Web Studio automatically opens the **Welcome — Choose Your Bridge Packs** onboarding screen so you can install packs (e.g., `elite_dangerous` or `devops_ops`) in one click—or skip to Pure Core connectors.
5. Keep `config.yaml`, `.env`, `edbridge.db`, `plugins/`, and `packs/` when upgrading — simply replace the executable files from a newer release zip. Installed `.ebpack` packs update independently via **Packs & Clients → Check Updates** or `edbridge update-packs`.

### 1.2 Docker (Remote / Multi-User Server)

Prebuilt multi-architecture (`linux/amd64` + `linux/arm64`) **Pure Core** images are published on every release tag to **`ghcr.io/10-bones/edbridge`** (with built-in `/api/v1/auth/status` health checks, SBOM, and provenance).

```bash
git clone https://github.com/10-bones/EDBridge.git
cd EDBridge
cp .env.example .env

# On Linux hosts, pre-create ./data owned by the non-root container UID/GID 1000:
mkdir -p ./data && sudo chown -R 1000:1000 ./data
```

Edit `.env` and set a one-time **`EDBRIDGE_SETUP_TOKEN`** (for first-run browser onboarding) and/or **`EDBRIDGE_API_TOKEN`** (for headless Bearer API clients), then pull and start the container:

```bash
docker compose pull && docker compose up -d
# Or build locally from source instead:
# docker compose up -d --build
```

- Pin a specific release anytime by setting `EDBRIDGE_VERSION=v3.5.0` in `.env` (defaults to `latest`).
- Open `http://127.0.0.1:8765/`, enter your `EDBRIDGE_SETUP_TOKEN` in **Bootstrap Setup Token**, and create your Admin account. You can remove `EDBRIDGE_SETUP_TOKEN` from `.env` afterward.
- On a fresh Pure Core container with 0 packs installed, Web Studio opens **Welcome — Choose Your Bridge Packs** right after Admin login so you can opt into the official signing key and install packs directly into `./data/packs/` (or click **Skip — Use Core Only**).
- Persistent state (`config.yaml`, `edbridge.db`, `.env`, `plugins/`, `packs/`) lives in `./data`, so container upgrades keep your installed packs and data intact.
- When exposing ED-Bridge remotely, put it behind an HTTPS reverse proxy (Caddy, Nginx, or Cloudflare Tunnel) and add your proxy IP/CIDR under `interfaces.http.trusted_proxies` in `config.yaml`.

### 1.3 From Source (Python 3.11+)

```powershell
git clone https://github.com/10-bones/EDBridge.git
cd EDBridge

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Optional: install official Bridge Packs as Python packages
pip install -e packages/edbridge-elite
pip install -e packages/edbridge-devops
pip install -e packages/edbridge-matrix

# Build the React Web Studio frontend (requires Node.js 20+)
cd web && npm ci && npm run build && cd ..

# Launch Pure Core and open Web Studio (install packs from the guided Pack Store or CLI)
edbridge run --open
```

If you have editable Python packs installed in your virtualenv (`pip install -e packages/edbridge-elite`), you can skip Python entry-point packs while still loading `.ebpack` files in `./packs/` with:

```bash
edbridge run --core-only --open
```

### 1.4 EDMC Desktop Companion Plugin

If you are using the **Elite Dangerous Bridge Pack** with **Elite Dangerous Market Connector (EDMC 5.8.0+)**:

1. Download **`EDBridge.zip`** from the [latest GitHub Release](https://github.com/10-bones/EDBridge/releases/latest) or directly inside **Web Studio → Packs & Clients → Elite Dangerous Pack → Download Companion**.
2. Extract the `EDBridge` folder into:
   ```text
   %LOCALAPPDATA%\EDMarketConnector\plugins\EDBridge
   ```
3. In **Web Studio → Packs & Clients**, click **Personal Config** on the EDMC companion to download your personal `edbridge_config.json` (contains your server URL and ingest token without modifying the verifiable plugin archive).
4. Restart EDMC, open **File → Settings → EDBridge**, verify your URL/token (or drop `edbridge_config.json` in the plugin folder), and click **Test Connection**.

> **Duplicate-Recorder Warning:** `raven_colonial.recorder` is **OFF by default** in both ED-Bridge and the EDMC plugin. Leave it disabled if you already run **SrvSurvey** or **EDMC-Ravencolonial**, or deliveries may be credited twice.

### 1.5 Upgrading from v2.x to v3.0.0

In **v3.x**, ED-Bridge Core launches in **Pure Core** mode (8 universal connectors only) and the four Elite Dangerous plugins (`elite_dangerous`, `raven_colonial`, `inara`, `edsm`) live inside the self-contained **`edbridge-elite.ebpack` (`v0.3.0+`)** Bridge Pack:

1. **Back up first:** Run `edbridge backup --out pre-v3-backup.zip` (or use **Configuration → Security & Network → Download Backup**).
2. **Keep your persistent files:** Preserve `config.yaml`, `.env`, `edbridge.db`, `plugins/`, and `packs/` when replacing `edbridge.exe` or pulling a newer container/source commit.
3. **Install/Upgrade `elite_dangerous`:**
   - **Web Studio:** Open **Welcome — Choose Your Bridge Packs** (or **Packs & Clients → Browse Catalog**), opt into the official Ed25519 key if desired, and click **Install** / **Update** on **Elite Dangerous Pack** (`v0.3.0+`).
   - **CLI:** Run `edbridge install-pack elite_dangerous --trust-official-key`.
   - **Legacy `packs/elite_dangerous/` folders:** Any legacy unpacked directory inside `packs/` is automatically and atomically upgraded to `packs/elite_dangerous.ebpack` with full rollback protection on failure.
   - **Source / Python wheel installs:** Update your editable package (`pip install --no-deps -e packages/edbridge-elite`) or install via `edbridge install-pack elite_dangerous`.

---

## 2. First-Run Setup & Dashboard

![Welcome — Choose Your Bridge Packs Onboarding](images/studio-pack-onboarding.png)

When you open Web Studio at `http://127.0.0.1:8765/`:

1. **Welcome — Choose Your Bridge Packs (First-Run Pack Store):** When an admin opens a fresh Pure Core install with zero packs installed, Studio displays a guided Pack Store picker:
   - Fetches the pre-configured signed catalog automatically (or lets you paste a custom catalog/pack URL or upload a local `.ebpack` file if offline).
   - Displays an unchecked opt-in control to pin the official Ed25519 publisher key (`ed25519:69396da87dc35bc0`)—**zero implicit trust**.
   - Select one or more packs and click **Install Selected Packs** to download, verify (SSRF + SHA-256 + Ed25519), and live-activate them immediately—or click **Skip — Use Core Only** to dismiss the screen (you can always open **Packs & Clients** later via the sidebar or the Dashboard Pure Core callout).
   - **Post-Install Guided Quick Setup:** Right after a pack finishes installing (both in first-run onboarding and via the **Quick Setup** button on any installed pack card under **Packs & Clients**), Studio renders an optional one-step **Guided Quick Setup** panel:
     1. **Credentials & Connections:** Enter optional plugin fields (for example Discord Webhook URL, Commander Name, Raven Colonial API key, or Service Health URL). Secrets are written strictly to `.env` (`${ENV_VAR}` placeholders in `config.yaml`) and existing ingest tokens are preserved without rotation.
     2. **Starter Recipes:** Select bundled templates/routes to import in the same atomic save—routes with empty destinations automatically bind to a newly created or selected destination.
     3. **Client Companion Downloads:** Download the immutable companion archive (`.zip`) and click **Personal Config** to generate a ready-to-drop config file with your live ingest token embedded.

![ED-Bridge Web Studio Dashboard](images/studio-dashboard.png)

2. **Setup Wizard:** Enter optional plugin credentials (for example a Discord Webhook URL or API keys). Secrets are written to `.env` and referenced via `${ENV_VAR}` placeholders in `config.yaml` — never stored in plain YAML unless you opt out.
3. **Dashboard (Real-Time SSE):** Displays live uptime, active plugins, data sources, routes, timers, recent run history, and the **Delivery Retry & Dead-Letter Queue**. A **`Live`** badge in the top-right indicates an active real-time Server-Sent Events stream (`GET /api/v1/stream`) for instant route, delivery, and event updates (falling back to 5-second polling automatically if disconnected). **Raw Event Inspector** also streams live `EventBus` payloads in real time with a **Pause Stream / Resume Stream** toggle.
   - Click **Trigger Now** to execute any route immediately, or **Dry Run** to preview formatted output without posting externally.
   - **Outbox & `uncertain` Delivery Reconciliation:** ED-Bridge uses an outbox-first, single-sender delivery pipeline. Transient errors (HTTP 429/5xx) retry automatically with exponential backoff and persistent `Retry-After` tracking. If a network drop happens *after* a non-idempotent POST may already have reached Discord, the row is marked **`uncertain`** rather than blindly reposted:
     - Check the target channel first.
     - If the message was **not** posted, click **Resend**.
     - If the message **was** posted, click **Mark delivered**. For `update_or_create` cards, you can optionally paste the verified Discord message ID into **Optional message ID** before clicking **Mark delivered** so future updates PATCH that exact message.

---

## 3. Installing & Using Plugins and Bridge Packs

### 3.1 Built-In Connectors vs. Bridge Packs

- **Universal Core Plugins (`src/edbridge/plugins/`, always available):**
  - **Destinations (`EventSink`):** `discord.webhook`, `discord.app` (Bot API with interactive buttons), `slack.webhook` (Block Kit + plain-text fallback), `gotify.push` (localhost/self-hosted push), `email_smtp`, `generic_webhook`, `ntfy`, `twilio_sms`.
  - **Sources / Enrichers:** `http_json` (generic JSON API poller & enricher).
- **Self-Contained Bridge Packs (`bridge-pack.yaml` v1.0):** Independently installable and updatable domain packages (`.ebpack` archives or Python wheels) bundling multi-file server plugins, CSP-sandboxed Studio tabs, authorized AI skills (`SKILL.md`), starter recipes, downloadable client companions, and Studio vocabulary overrides.
  - Official packs published in the signed release catalog: **`edbridge-elite.ebpack`** (v0.3.0+, 100% self-contained Elite Dangerous, Raven Colonial, Inara, EDSM plugins, Builds tab, AI skills, and EDMC companion), **`edbridge-devops.ebpack`** (HTTP `/healthz` monitor, CI/CD relay companion, OpsBridge branding), and **`edbridge-matrix.ebpack`** (standalone `matrix.room` destination sink with safe HTML formatting and `m.replace` in-place live edits for self-hosted Conduit/Synapse or federated Matrix rooms).

### 3.2 Trusting the Official Publisher Key

Official `.ebpack` archives and `pack-index.json` catalogs are signed with Ed25519 key **`ed25519:69396da87dc35bc0`** (`edbridge-official.pub` attached to every release). ED-Bridge enforces **zero implicit trust** — no publisher key is auto-trusted on startup until an administrator explicitly pins it.

- **One-Click in Web Studio (Recommended):** Click **Trust Official ED-Bridge Key** in **Web Studio → Packs & Clients** (inside the Install Bridge Pack panel) or in **Configuration → Security & Network → Pinned Ed25519 Publisher Keys**.
- **One-Command in CLI:**
  ```bash
  edbridge trust-key --official
  edbridge trust-key --list
  ```
- **Manual PEM Key (Third-Party Publishers):** Paste any publisher's SPKI PEM in **Configuration → Security & Network → Pinned Ed25519 Publisher Keys**, or run:
  ```bash
  edbridge trust-key publisher.pub --publisher "Community Author"
  ```

### 3.3 Installing Bridge Packs (Upload, URL, or Signed Catalog)

![Bridge Packs & Official Catalog Browser](images/studio-packs-catalog.png)

Open **Web Studio → Packs & Clients** (Admin role):

1. **Upload File:** Select any `.ebpack` archive on disk. Studio inspects its manifest, SHA-256 tree digest, and Ed25519 signature before showing the **Install & Activate** button.
2. **Install from URL:** Paste an HTTPS `.ebpack` URL (plus optional 64-hex SHA-256 checksum), click **Inspect URL**, review the verification report, and click **Install**.
3. **Browse Catalog & Check Updates:** Pre-filled out of the box with the official signed catalog URL:
   ```text
   https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json
   ```
   Opening **Browse Catalog** automatically fetches verified packs, highlights `Update Available: vX → vY` badges for newer versions of already-installed packs, and lets you install or upgrade in one click. You can also click **Check Updates** at the top of **Packs & Clients** anytime (checks both ED-Bridge Core releases and installed packs), or edit/clear catalog URLs (`pack_catalog_urls: []`) for air-gapped deployments under **Configuration → Security & Network → Bridge Pack Catalog URLs**.
4. **Opt-In Background Update Badge:** Background update checks are **off by default** (`app.update_check_enabled: false`) so ED-Bridge never phones home without explicit consent. Admins can enable periodic background checks (1–168 hour interval, obeying your Outbound Network & SSRF Policy) under **Configuration → Security & Network → Opt-In Background Update Checks**. When newer Core releases or signed Pack updates are found, Web Studio displays live count badges on **Packs & Clients** and **Configuration** in the sidebar, plus release links and one-click pack upgrades.
5. **`min_core_version` Enforcement & One-Click Pack Rollback:** Bridge Packs declare `pack.min_core_version` in `bridge-pack.yaml` and `pack-index.json`. Inspection, installation, catalog browsing, and update checks automatically verify compatibility against your running Core version and display a `Requires Core >= vX.Y.Z` badge when a Core upgrade is needed first. Whenever an existing directory/archive pack is upgraded to a new version, ED-Bridge automatically preserves the previous `.ebpack` snapshot in `packs/.rollback/<pack_id>.ebpack` (outside the active verified tree) and shows a one-click **Rollback to vX.Y.Z** button on the pack card (or run `edbridge rollback-pack <pack_id>`).

**Equivalent CLI commands:**
```bash
# Install directly by catalog pack_id (optionally pinning the official key explicitly)
edbridge install-pack elite_dangerous --trust-official-key
edbridge install-pack devops_ops

# Check for and apply Bridge Pack updates from configured signed catalogs
edbridge update-packs --check
edbridge update-packs
edbridge update-packs --pack elite_dangerous

# Roll back an upgraded directory pack to its previous saved snapshot
edbridge rollback-pack elite_dangerous

# Install from local file or HTTPS URL (with optional SHA-256 verification)
edbridge install-pack dist/edbridge-devops.ebpack
edbridge install-pack https://github.com/10-bones/EDBridge/releases/latest/download/edbridge-devops.ebpack --sha256 <64-hex>

# List installed packs and their signature status
edbridge packs
```

### 3.4 Applying Starter Recipes & Companion Downloads

Every installed pack card in **Packs & Clients** lets you:
- **Import Starter Recipes:** Click **Preview & Import** on any recipe to inspect the templates, targets, and routes it creates, choose a target destination, and apply it in one click (or via CLI: `edbridge apply-recipe <pack_id> <recipe_id> --destination <dest_id>`).
- **Download Client Companions:** Download the immutable companion ZIP (verified via `X-EDBridge-Companion-SHA256`) and separately click **Generate Config** to produce your per-user config file.
- **Open Sandboxed Pack Tabs:** Packs that provide custom UI tabs (e.g. *Colonization Builds* or *Service Health*) appear automatically in the left sidebar and run inside a strict CSP sandbox.

### 3.5 Configuring Standalone, Drop-In, Subprocess & Remote Plugins

- **Enable & Configure Plugins:** Open **Configuration → Plugins / Extensions** to toggle plugins, adjust settings, review granted permissions, and check alignment status.
- **Add Data Sources & Destinations:**
  - Go to **Configuration → Data Sources (Targets)** to add pollers/ingestors (or use the **API Target Analyzer** to probe a JSON endpoint automatically).
  - Go to **Configuration → Destinations** to configure Discord Webhooks, Discord App channels, Slack Incoming Webhooks, Gotify, Matrix rooms (when `edbridge-matrix` is installed — supports `m.replace` live edits), SMTP email, ntfy, Twilio SMS, or generic webhooks, and click **Test** to send a test message through the outbox pipeline.
  - **Localhost Dev Stack (Zero Cloud Accounts):** Run `docker compose -f docker-compose.dev.yml up -d` followed by `python scripts/dev_bootstrap_local.py` to spin up local **Matrix Conduit** (`127.0.0.1:6167`) and **Gotify** (`127.0.0.1:8080`) test containers with auto-generated `config.yaml` snippets. See [Local Development Destination Stack](local_dev_stack.md).
- **Drop-In Plugins:** Place community plugins in `plugins/<plugin_name>/plugin.py` next to `edbridge.exe` or `config.yaml`. Verify and pin them before enabling `strict` trust mode:
  ```bash
  edbridge verify-plugin plugins/my_plugin/plugin.py --strict
  edbridge trust-plugin plugins/my_plugin/plugin.py
  ```
- **Isolated Runtimes (`subprocess` / `remote`):** In `config.yaml`, set `isolation: "subprocess"` to run untrusted or polyglot plugins in a secret-scrubbed child process, or `isolation: "remote"` to connect to an `edbridge serve-plugin` HTTP microservice signed with Standard Webhooks v1. See [Plugin SDK Guide](plugin_sdk.md#9-distributed-plugin-runtime-subprocess--remote) for full examples.

### 3.6 Setting Up the Discord Interactive Bot

![Discord Bot Gateway & RBAC Configuration](images/studio-discord-bot.png)

To use interactive message buttons (`discord.app`) and `/edbridge` slash commands:

1. Open **Configuration → Discord Bot** in Web Studio.
2. Choose **Gateway WebSocket** *(recommended — outbound only, zero open ports)* or **HTTP Interactions** (`POST /discord/interactions`, requires your 64-hex Ed25519 Public Key).
3. Enter your **Application ID**, **Bot Token** (stored safely in `.env` as `${DISCORD_BOT_TOKEN}` by default), optional **Guild IDs**, and **Discord Role → Route RBAC** mappings (authorization is fail-closed by default).
4. Click **Save & Reload**, then click **Register Slash Commands**.
5. Create a destination of type `discord.app` in **Configuration → Destinations** pointing to your channel ID.

---

## 4. Using the Visual Report & Post Builder (Editor)

![Visual Report & Post Builder with Live Discord Preview](images/studio-report-builder.png)

Open **Report Builder** in the Web Studio sidebar to design reusable templates for Discord embeds, emails, push alerts, SMS, or JSON webhooks without writing Python.

### 4.1 Choosing an Editor Mode

Use the **Editor** selector at the top of the composer to switch seamlessly between editors (your choice is saved locally in your browser):

| Editor Mode | Best For |
| --- | --- |
| **Visual (TipTap)** *(Default)* | Rich WYSIWYG editing with atomic `{{field}}` pills you can click/insert without breaking syntax, plus formatting toolbar shortcuts. |
| **Visual (Lite)** | Lightweight rich-text fallback for low-resource browsers. |
| **Markdown** | Raw CommonMark + `{{expression}}` editing with full control over blocks and formatting. |
| **Plugin Editors** | Any custom sandboxed editor contributed by an installed plugin/pack (`StudioEditorSpec`). |

### 4.2 Selecting Data Source, Destination & Format Gauges

1. **Template ID & Name:** Click **New Template** (or select an existing template / starter preset).
2. **Event Type (`target_type`):** Pick the event schema your template formats (for example `ravencolonial.project.snapshot` or `devops_ops.health.checked`). The **Live Preview** immediately loads a sample payload for that event type.
3. **Target Destination (`target_destination`):** Pick the destination server/channel you are targeting.
   - The editor reads the destination's **`DestinationFormatSpec`** and displays live **character and field gauges** (for example Discord's 256-char title, 4,096-char description, 25-field, and 6,000-total-character limits, or SMS segment counts).
   - Over-limit fields highlight immediately in the editor before you save.

### 4.3 Inserting Dynamic Fields, Chips & Block Builders

Click inside **Title**, **Body**, **Field Name/Value**, **Footer**, or **URL**, then insert dynamic values in three ways:

1. **Pinned Field Chips:** Click any chip above the editor (e.g., `Actor Name`, `Location`, `Progress %`, `Progress Bar`, `Inventory List`, `Relative Time`) to insert its `{{...}}` pill at your cursor. You can pin/unpin your own frequently used chips.
2. **Raw Data Explorer (Right Pane):** Expand the live sample event tree and click any field to insert its exact dotted path (`{{data.station_name}}`) or pin it as a reusable chip.
3. **Visual Block Builders (Toolbar):**
   - **Loop / Table Builder (`#each`):** Generate formatted bullet lists or monospace tables over arrays/dicts with optional filtering (`where`), sorting (`sort_by`), and `limit`.
   - **Conditional Builder (`#if` / `else`):** Show or hide sections based on comparisons (`==`, `!=`, `>`, `>=`, `<`, `<=`).
   - **Aggregate Builder:** Insert `sum(...)`, `count(...)`, `avg(...)`, `min(...)`, `max(...)`, `join(...)`, `first(...)`, or `last(...)` expressions across list items or batched events.

### 4.4 Template Expressions & Filter Reference

All expressions run in a safe, declarative evaluator (zero `eval()` / no arbitrary code execution). Chain filters with `|`:

```text
{{progress.percent | progress_bar:12}}  {{progress.percent | percent:1}}
{{inventory.total | number}}t remaining — updated {{timestamp | relative}}
{{actor.name | default:Unknown | upper}}
```

| Filter / Helper | Example | Output / Behavior |
| --- | --- | --- |
| `default:<val>` | `{{actor.name \| default:Unknown}}` | Fallback when value is empty/missing. |
| `number` / `int` / `float:N` / `round:N` / `compact` | `{{qty \| number}}`, `{{qty \| compact}}` | `12,450`, `12.5k`, fixed decimals. |
| `percent` / `percent:N` | `{{progress.percent \| percent:1}}` | `64.5%`. |
| `progress_bar:W` | `{{progress.percent \| progress_bar:12}}` | `████████░░░░` (width 4–30). |
| `top_list:N` | `{{inventory.items \| top_list:6}}` | Formatted top-N bullet list of items. |
| `entries` | `{{#each data.counts \| entries}}` | Converts an object/dict into `{key, value}` pairs. |
| `where:field:val` / `where_ne:field:val` | `{{items \| where:status:open}}` | Filters list items by field equality/inequality. |
| `sort_by:field:asc\|desc` / `limit:N` | `{{items \| sort_by:qty:desc \| limit:5}}` | Sorts and slices list items (up to 200). |
| `pad:W` / `pad_left:W` / `truncate:N` | `{{name \| truncate:20 \| pad:22}}` | Fixed-width alignment for monospace code blocks. |
| `upper` / `lower` / `title` / `join:sep` | `{{tags \| join:", "}}` | Text casing and list joining. |
| `datetime` / `relative` / `relative:R` | `{{timestamp \| relative}}` | UTC timestamp or Discord dynamic `<t:...>` timestamp. |
| `sum()` `count()` `avg()` `min()` `max()` | `{{sum(inventory.items[].value) \| number}}` | Numeric aggregation across arrays or batches. |
| `{{#each path}}...{{/each}}` | `{{#each items}}- {{name}}{{/each}}` | Repeats a block for each item (up to 200). |
| `{{#if a >= b}}...{{else}}...{{/if}}` | `{{#if progress.percent >= 100}}Done!{{/if}}` | Conditional rendering (nested up to depth 8). |

### 4.5 Post Mode (`create` vs `update_or_create`) & Batch Mode

Open **Template Settings** (gear button in the top bar of the composer) to configure delivery and batching:

- **Post Mode:**
  - **`create`:** Posts a brand-new message every time the route runs (best for alerts, deliveries, and logs).
  - **`update_or_create`:** Edits the existing message in place via HTTP `PATCH` using the **Update Key** (for example `status:{{target_id}}` or `board:{{data.build_id}}`). If the original message was deleted in Discord, ED-Bridge clears the cached message ID and posts a fresh message automatically.
- **Batch Mode** (for debounced or digest routes receiving multiple events at once):
  - **`latest`:** Renders one message from the most recent event (with batch aggregates available).
  - **`per_event`:** Renders one message per event in the batch.
  - **`summary_list`:** Combines all events into one digest using the **Item Template** for each event.

### 4.6 Interactive Action Buttons (`discord.app`)

In the **Interactive Action Buttons** section (up to 25 buttons across 5 rows):

1. Click **Add Button** and pick an action type:
   - **`trigger_route`:** Triggers an ED-Bridge route when clicked in Discord (enforces Discord Role → Route RBAC).
   - **`fire_timer`:** Fires a scheduled timer immediately (restricted to Discord Admin roles).
   - **`link`:** Opens an `http://` or `https://` URL (supports `{{field}}` placeholders).
2. Choose a label (up to 80 chars) and Discord button style (`primary`, `secondary`, `success`, `danger`, `link`).
3. Buttons appear in the **Live Preview** immediately. If your selected destination is a plain `discord.webhook`, the builder displays a clear reminder that action buttons require a **`discord.app`** Bot destination.

### 4.7 Live Preview, Saving & Wiring to a Route

1. Review the **Live Preview** pane on the right — it renders your template through the real backend CommonMark renderer (`POST /api/v1/templates/preview`) matching Discord embeds, email HTML, SMS, or push layouts.
2. Click **Save Template** (atomically writes `config.yaml` and hot-reloads).
3. Open **Routes & Schedules** in the sidebar:
   - Create or edit a route, set **Formatter / Template** to your template ID, choose your **Trigger Mode** (`event_driven`, `timed` cron/interval, or `manual`), select your **Destinations**, and save.
   - Return to **Dashboard** and click **Dry Run** to verify the exact rendered output before clicking **Trigger Now** or waiting for live events.

### 4.8 Monitoring Deliveries & Run History

Open **Deliveries & History** in the Web Studio sidebar to inspect durable outbound delivery state and route execution history in real time (via SSE `/api/v1/stream`):

- **Delivery Outbox Tab:** Filter by status (`Needs Attention`, `Uncertain`, `Dead-Letter`, `Pending / Retrying`, `Delivered`, `Dismissed`), route, workspace/campaign, or destination. Click any row to inspect provenance targets, `seq` / lease metadata, rendered payload, and full error details.
  - **Retry Now / Dismiss:** Available to users with `card.send` on the delivery's campaign (non-retryable diagnostic dead-letters disable Retry and can only be dismissed after inspection).
  - **Uncertain Reconciliation (Admin):** When an upstream connection drops mid-send, verify in the destination channel whether the message landed, then click **Resend** or **Mark delivered** (optionally binding a verified external message ID for `update_or_create` cards).
- **Run History Tab:** Audit every route run with trigger mode, workspace/campaign, provenance targets, event/message counts, latency, and errors.

---

## 5. Backup, Restore & Scrubbed Diagnostics

### 5.1 One-Click Export in Web Studio

Open **Configuration → Security & Network → Backup & Diagnostics** (Admin role):

- **Download Backup (.zip):** Uses SQLite's online `.backup()` API to create a consistent WAL-safe snapshot of `edbridge.db` plus `config.yaml` and a SHA-256 `backup-manifest.json`. By design, **HTTP backup exports never include `.env` secrets**.
- **Export Diagnostics (.json):** Generates a troubleshooting report containing runtime versions, plugin alignment/trust status, installed packs, outbox counts, recent run history, and masked configuration. All secrets—including API keys, bot tokens, passwords, Bearer headers, URL credentials, and Discord/Slack/Telegram webhook URLs—are automatically redacted before download.

### 5.2 CLI Backup, Restore & Diagnostics

```bash
# WAL-safe backup of edbridge.db + config.yaml (.env excluded by default)
edbridge backup --config config.yaml --out edbridge-backup.zip

# Opt-in to include .env secrets (store the resulting archive securely!)
edbridge backup --config config.yaml --out full-backup.zip --include-env

# Verify archive safety, manifest, and SHA-256 checksums without modifying files
edbridge restore edbridge-backup.zip --inspect-only

# Restore onto a clean directory (honors database_path from archive's config.yaml)
edbridge restore edbridge-backup.zip --config ./config.yaml

# Overwrite existing live files (stop the ED-Bridge daemon first; cleans stale -wal/-shm sidecars)
edbridge restore edbridge-backup.zip --config ./config.yaml --force

# Also restore .env if present in the archive (skipped by default)
edbridge restore full-backup.zip --config ./config.yaml --restore-env --force

# Export a secret-scrubbed diagnostics JSON file for bug reports
edbridge diagnostics --config config.yaml --out diagnostics.json
```

> **Restore Safety:** `edbridge restore` validates every ZIP entry against path traversal, symlinks, and oversized payloads, verifies all SHA-256 digests against `backup-manifest.json`, runs SQLite `PRAGMA integrity_check` in a temporary staging directory before touching live files, refuses to overwrite existing files without `--force`, and removes stale `-wal`/`-shm` sidecars after atomically replacing `edbridge.db`.

---

## 6. Tiered Security Profiles & Open-Source Security Integrations

For one-click security tiers (`personal`, `shared`, `hardened`), Prometheus `/metrics`, Fail2ban/Loki/Wazuh JSONL security audit logging, Authelia/Authentik/Caddy reverse-proxy SSO, and `${file:/run/secrets/...}` file-backed secrets, see **[Tiered Security Profiles & Security Integrations](security_integrations.md)**.
