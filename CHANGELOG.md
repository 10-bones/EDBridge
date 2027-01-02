# Changelog

All notable changes to **ED-Bridge** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [3.6.0] - 2027-01-01

### Added
- **Tiered Security Profiles (`personal` / `shared` / `hardened`):**
  - Added transparent, reversible security presets over standard Core security knobs (`src/edbridge/core/security_profiles.py`, `POST /api/v1/security/profile`, CLI `edbridge security-profile show|apply`, and 1-click preset cards in **Web Studio → Configuration → Security & Network**).
  - Supports **Personal / Local Dev** (`local`, `warn`, private LAN allowed), **Shared / Team Homelab** (`remote`, `warn`, HTTPS egress, LAN blocked), and **Hardened / Production** (`remote`, `strict` Ed25519 signing, HTTPS egress, JSONL security audit log, Prometheus `/metrics`), with anti-lockout guards and exact `custom` drift detection.
- **Opt-In Prometheus `/metrics` Endpoint (Zero Extra Dependencies):**
  - Added `GET /metrics` (`src/edbridge/interfaces/http/metrics_routes.py`, `interfaces.http.metrics_enabled: false` by default) emitting Prometheus Text Exposition Format 0.0.4 (`edbridge_info`, `edbridge_up`, `edbridge_uptime_seconds`, `edbridge_plugins_loaded`, `edbridge_packs_loaded`, `edbridge_outbox_items`, `edbridge_deliveries_sent_total`, `edbridge_security_events_total`, `edbridge_audit_log_errors_total`, `edbridge_audit_log_dropped_total`).
  - Authenticates via an optional secret-masked `interfaces.http.metrics_token` Bearer header or Admin session (rejects mismatched Bearer tokens even in `local` mode).
- **Opt-In Structured JSONL Security Audit Log (`src/edbridge/core/audit.py`):**
  - Added `app.security_audit_log_path` writing secret-scrubbed single-line JSONL records via a non-blocking bounded background daemon thread with atomic `0o600` + `O_NOFOLLOW` / parent-component `O_DIRECTORY` symlink protection for direct ingestion by **Fail2ban**, **Grafana Loki / Promtail**, **Wazuh**, and SIEMs.
  - Resolves real client IPs right-to-left from `X-Forwarded-For` past configured `trusted_proxies` so Fail2ban bans attackers rather than reverse proxies, and confines HTTP-configured paths to relative `.jsonl`/`.log` files inside ED-Bridge's config/data directory.
- **Opt-In Trusted Reverse-Proxy SSO (`Authelia`, `Authentik`, `Traefik`, `Caddy`):**
  - Added fail-closed proxy identity mapping (`interfaces.http.trusted_proxy_auth_enabled`, `trusted_proxy_user_header`, `trusted_proxy_groups_header`, `trusted_proxy_admin_groups`, `trusted_proxy_operator_groups`, `trusted_proxy_default_role: none|member|operator`) — strictly ignored unless `trusted_proxies` CIDRs match the TCP peer, never falling through to `local-admin`, rejecting disabled local users case-insensitively, satisfying `needs_setup` / deployment guards for pure SSO deployments, revoking proxy-origin SSE streams on reload, and adapting Web Studio's sidebar badge (`SSO`).
- **File-Backed Secret References (`${file:/run/secrets/...}`):**
  - Added `${file:/path}` and `${file:/path:-default}` expansion in `src/edbridge/core/config.py` and `config_manager.py` for Docker Secrets, Kubernetes Secret mounts, Vault Agent, SOPS, and systemd `LoadCredential` — strictly scoped to secret fields in secret-bearing sections, confined to `/run/secrets`, `$CREDENTIALS_DIRECTORY`, or OS-env `EDBRIDGE_SECRET_DIRS`, with 64 KiB bounded reads and trailing newline stripping.
- **Documentation (`docs/security_integrations.md`):**
  - Added copy-pasteable guides for Security Profiles, Prometheus scrape config, Fail2ban filter/jail, reverse-proxy SSO header stripping, and file-backed secrets.

---

## [3.5.1] - 2027-01-01

### Security & Hardening
- **Slack, Gotify, Matrix & Outbound HTTP Hardening (`core/markup.py`, `core/net.py`, `core/config_manager.py`, `core/pipeline_helpers.py`, `plugins/slack/`, `plugins/gotify/`, `packages/edbridge-matrix/`):**
  - Escaped `&`, `<`, `>` in `render_slack()` before expanding `[[ts:...]]` tokens and validated `http(s)` links, and escaped Slack `mrkdwn` fields, footers, and tags to prevent `<!channel>`/`<!here>` mention and link spoofing.
  - Added `X-Gotify-Key` to cross-origin redirect stripping, config secret masking, and error sanitization; added Slack `/services/T.../B.../<secret>` redaction in error messages; upgraded `safe_request()` to enforce `PolicyEnforcingResolver` across redirect hops and disabled redirects on Slack/Gotify/Matrix writes.
  - Classified mid-flight transport errors (`ClientOSError`, `TimeoutError`, `aiohttp.ClientError` excluding `ClientConnectorError`) as `uncertain` instead of safe-retry across Slack, Gotify, and Matrix; enforced deterministic Matrix `txnId` from `idempotency_key`; restricted Matrix `posted_messages` invalidation strictly to event-level `404 M_NOT_FOUND` (preserving state on proxy/room 404s); clamped all `Retry-After` / `retry_after_ms` values with `math.isfinite()` and a `<= 86,400s` ceiling.
  - Tightened `validate_external_message_id()` (`\Z`, rejecting degenerate `$:` / `$...`) and rejected query/fragment/userinfo on Gotify `server_url` and Matrix `homeserver_url`; fixed Gotify `text/plain` rendering via `render_plain()`; enforced Slack 40,000-char Block Kit total budget and 3,000-char `image_url` limit; switched Slack target matcher to exact `hooks.slack.com` host matching.
- **CI/Release Supply-Chain Pinning (`.github/workflows/ci.yml`, `.github/workflows/release.yml`, `.github/dependabot.yml`):**
  - Pinned all GitHub Actions in CI and Release workflows to immutable 40-character commit SHAs, added top-level `permissions: { contents: read }` in `ci.yml`, added a `verify-version` prerequisite job in `release.yml` verifying `pyproject.toml == __version__ == web/package.json == tag`, and enabled weekly Dependabot updates for `github-actions`.

### Fixed
- **Deliveries RBAC, Pipeline & CLI (`core/state_outbox.py`, `core/templates.py`, `interfaces/http/deliveries_routes.py`, `interfaces/cli/main.py`):**
  - Eliminated non-admin 500-row outbox starvation by streaming RBAC-filtered rows and computing unfiltered authorized status counts; rejected empty-comma `?status=,,,` with HTTP 400; wrapped `handle_reconcile_delivery()` in `acquire_runtime_generation()` (HTTP 503 during reloads).
  - Scoped `template_uses_batch_context()` strictly to `{{ ... }}` expression spans across renderable fields (no prose/metadata false positives); held strong object references in `encoded_events_cache`; URL-encoded `route_id` in CLI `--remote` `trigger` and `history`.
- **Local Dev Stack (`docker-compose.dev.yml`, `scripts/dev_bootstrap_local.py`):**
  - Pinned Conduit (`v0.10.18`) and Gotify (`2.9.1`) images, added `CONDUIT_REGISTRATION_TOKEN` + UIAA `m.login.registration_token` registration flow, switched room lookup to explicit `#room_alias:server` resolution (never picking `#admins:localhost`), disabled HTTP redirects, required `https://` with `--allow-remote`, and added cold-start readiness retries.
- **Web Studio Races, Per-Row RBAC, Accessibility & Docs (`web/src/`, `docs/`):**
  - Fixed stale-closure refreshes and unmount races in `DeliveriesView` and `DashboardView`, keyed `DashboardView` by user ID, debounced destination filtering and decoupled outbox/history fetches, enforced per-row campaign `card.send` RBAC, added ARIA roles/keyboard support (`tablist`/`tab`/`aria-expanded`/focusable stat cards), guarded preview `<img src>` and Core `release_url` with `http(s)`-only checks, added Uninstall busy state and inline catalog error recovery in `PacksPanel`, and synchronized all documentation references.

---

## [3.5.0] - 2026-12-31

### Added
- **Standalone Matrix Room Connector Bridge Pack (`packages/edbridge-matrix/`, `matrix.room`):**
  - Added an opt-in, zero-extra-dependency Bridge Pack (`edbridge-matrix` v0.1.0, MIT) providing the **`matrix.room`** destination sink without expanding Pure Core or overriding Studio branding/vocabulary.
  - Posts idempotent `PUT /_matrix/client/v3/rooms/{roomId}/send/m.room.message/{txnId}` messages with `Authorization: Bearer` headers, XSS-safe `org.matrix.custom.html` + plain-text fallback, `http(s)`-only link/media filtering, `safe_request()` SSRF enforcement, `429 M_LIMIT_EXCEEDED` `retry_after_ms` parsing, `uncertain` disposition on connection drops, and live `/_matrix/client/versions` + `/whoami` format probing.
  - Supports **in-place live edits (`m.replace`)** when `post_mode: update_or_create` and `update_key` are configured — preserving the original `event_id` across repeated edits and durably clearing stale `posted_messages` on `404`/`M_NOT_FOUND` before recreating.
  - Updated `validate_external_message_id()` to accept optional leading `$` for Matrix event IDs during uncertain delivery reconciliation while continuing to reject `$`, `$$...`, `$..`, path separators, queries, fragments, whitespace, and >128-char inputs.
  - Integrated **`edbridge-matrix.ebpack`** into `scripts/build_release_assets.py`, `scripts/smoke_packaging.py`, `.github/workflows/ci.yml`, and `.github/workflows/release.yml` (3 signed packs in `pack-index.json`, 8 GitHub Release assets, Pure Core Docker image unaffected).

### Changed / Refactored
- **Core Runtime Modularization (`state.py`, `app.py`, `pipeline.py`):**
  - Split `src/edbridge/core/state.py` (`3,033 → 1,248` lines, `-59%`) into `state.py`, `state_auth.py`, and `state_outbox.py` (`StateStore(AuthStateMixin, OutboxStateMixin)`) preserving all SQLite durability, lease-fencing, migration, and export invariants.
  - Split `src/edbridge/core/app.py` (`4,527 → 1,446` lines, `-68%`) into `app.py`, `app_packs.py`, `app_updates.py`, `app_plugins.py`, and `app_deliveries.py` (`BridgeApp` facade API and logger unchanged).
  - Split `src/edbridge/core/pipeline.py` (`2,652 → 1,280` lines, `-52%`) into `pipeline.py`, `pipeline_helpers.py`, and `pipeline_simulator.py` with full backwards-compatible helper re-exports.
- **Web Studio `ReportBuilderView.tsx` Modularization (`2,900 → 1,869` lines, `-36%`):**
  - Extracted 8 focused modules under `web/src/components/report_builder/`: `templateHelpers.ts`, `ActionsEditor.tsx`, `PreviewOutputCard.tsx`, `MailMergeFlowBar.tsx`, `FormattingToolbar.tsx`, `PinnedFieldPalette.tsx`, `TemplateSettingsCard.tsx`, and `EnricherStagePanel.tsx`.

---

## [3.4.1] - 2026-12-30

### Added
- **Gotify Self-Hosted / Localhost Push Core Connector (`src/edbridge/plugins/gotify/`, `gotify.push`):**
  - Added an 8th universal domain-agnostic Core connector for zero-account local development and homelab push servers (`POST /message` with `X-Gotify-Key`, Markdown display, severity-to-priority mapping `0–10`, `http(s)`-only click URLs and `bigImageUrl`, `safe_request()` SSRF protection, secret-masked `app_token`, `GET /version` format probing, auto-detection via `match_analyzed_target()`, and `uncertain` disposition on interrupted POST connections).

### Performance
- **Eliminated `O(N²)` `events_json` & `ReportDataset` Fan-Out (`core/templates.py`, `core/pipeline.py`, `core/state.py`):**
  - Added conservative `template_uses_batch_context()` scanning (`dataset`, `aggregates`, `events`) so `per_event` templates without batch context skip redundant `ReportDataset` construction and store strictly `[events[i]]` per outbox row (guarded by 5 safety checks including `not route.update_key` and `len(messages) == len(enriched)`; everything else fails closed to full batch provenance).
  - Added a per-batch `encoded_events_cache` inside `StateStore.enqueue_outbound()` so shared `events` lists are JSON-serialized once per transaction instead of `N` times.
  - Cut `test_audit_scheduler_continuations_bisection_and_fingerprints` from `119.22s → 6.04s` (**19.7× faster**) and trimmed CI backend runs by ~35–43% across Ubuntu and Windows.

### Changed / Refactored
- **Completed `studio_routes.py` Modularization (`4,692 → 751` lines, `-84%`):**
  - Extracted the remaining four domain route modules (`stream_routes.py`, `campaigns_routes.py`, `templates_routes.py`, `config_routes.py`) alongside the six from `v3.4.0` with zero behavior, RBAC, or route-path changes.
- **Faster, Hang-Proof Multi-Arch Docker Builds (`Dockerfile`, `.github/workflows/release.yml`):**
  - Switched Stage 1 to `FROM --platform=$BUILDPLATFORM node:22-alpine AS web-build` so `linux/arm64` builds never emulate Node.js under QEMU, and added `timeout-minutes: 30` to `publish-docker`.

---

## [3.4.0] - 2026-12-29

### Added
- **Deliveries & History Observability View (`web/src/views/DeliveriesView.tsx`, `GET /api/v1/deliveries`, `GET /api/v1/history`):**
  - Added a dedicated lazy-loaded **Deliveries & History** Studio view (`DeliveriesView` chunk, 22.7 kB / 6.3 kB gzip) with live SSE updates (and 5s polling fallback), clickable status summary cards (`Uncertain`, `Dead-Letter`, `Retrying`, `Runs Shown`), and a live sidebar attention badge.
  - Added optional RBAC-enforced query filters: `route_id`, `campaign_id`, and `destination_id` on `GET /api/v1/deliveries` (with authoritative `non_retryable` flags from `is_non_retryable_delivery()`) and `campaign_id` / `status` on `GET /api/v1/history` (preserving cursor pagination).
  - Outbox rows show `non-retryable` badges with disabled `Retry Now` (keeping `Dismiss` enabled), uncertain reconciliation (`Resend` / optional `external_message_id` / `Mark delivered`), inline `409 Conflict` alert banner + auto-refresh, and expandable metadata/payload panels (`seq`, `lease_generation`, `update_key`, `idempotency_key`, provenance targets). History rows display `campaign_id` and parsed `targets_json` provenance chips with expandable run details.
  - Polished `DashboardView.tsx` inline outbox with `non-retryable` badges, disabled retries, `409` auto-refresh, and `View Outbox →` / `View All History →` shortcuts.
- **Slack Incoming Webhook Core Connector (`src/edbridge/plugins/slack/`, `slack.webhook`):**
  - Added a 7th universal domain-agnostic Core connector posting Block Kit payloads (reusing `render_slack()` and `render_plain()`) with top-level plain-text notification fallback, optional colored severity sidebar attachments, chunked `mrkdwn` sections (≤3,000 chars, ≤50 blocks), up to 20 structured fields, safe `http(s)`-only URL/image filtering, `safe_request()` SSRF protection, secret-masked `webhook_url`, `HTTP 429` `Retry-After` parsing (`retry_queued`), `uncertain` disposition on interrupted POST connections, and `hooks.slack.com/services/...` auto-detection.

### Changed / Refactored
- **Modularized `studio_routes.py` (`4,692 → 2,733` lines, `-42%`):**
  - Extracted six cohesive domain route modules with zero behavior or RBAC changes: `deliveries_routes.py`, `ai_routes.py`, `discord_app_routes.py`, `auth_routes.py`, `security_routes.py`, and `packs_routes.py`.
- **CI & Dockerfile Hygiene:**
  - Upgraded Docker GitHub Actions across `.github/workflows/ci.yml` and `.github/workflows/release.yml` to Node.js 24 major tags (`setup-buildx-action@v4`, `build-push-action@v7`, `setup-qemu-action@v4`, `login-action@v4`, `metadata-action@v6`), clearing all Node.js 20 deprecation warnings.
  - Added `# check=skip=SecretsUsedInArgOrEnv` header directive in `Dockerfile` (with comment noting `EDBRIDGE_AUTH_MODE` is a non-secret mode flag), clearing the BuildKit lint warning.
- **Test Suite Structure & Speed:**
  - Split the monolithic `test_audit_wave2_security_and_correctness_regressions` test in `tests/core/test_route_simulator.py` into 7 focused tests sharing `_wave_audit_app` with exact AST assertion parity (`244` assertions, `12` `pytest.raises`).
  - Switched the `A3` dynamic bisection fixture from `500 × 1,200` chars to `10 × 60,000` chars (same `>524,288` bisection path, cutting local test time from `119s → ~40–50s` and CI backend times by 22–70s) and fixed a continuation lock-release race in `P2-09`.

---

## [3.3.0] - 2026-12-28

### Added
- **Interactive Route Dry-Run & Event Replay Simulator (`core/pipeline.py`, `POST /api/v1/routes/simulate`, `web/src/components/RouteSimulatorPanel.tsx`):**
  - Added a 4-stage side-effect-free simulation and replay pipeline (Filter → Enrich → Format → Destination Fit) exposed via REST API and Web Studio (`RoutesView.tsx`, `EventsView.tsx`) with live and plugin sample loading, per-event match diagnostics, `Fit Failed` badge precedence, and zero database/outbox/sink mutations during dry runs.
- **Shared Provenance & Target-Scoped Authorization Helpers (`core/auth.py`, `core/state.py`):**
  - Added `run_history.targets_json` with idempotent migration and cursor-paginated `get_run_history_filtered()` to eliminate fixed-limit pagination starvation for restricted members.
  - Added `can_view_run_history_row()` and `can_access_delivery_item()` shared across HTTP endpoints (`server.py`, `studio_routes.py`) and local AI orchestrator tools (`ai/orchestrator.py`), preserving exact registered target IDs and tracking contributing targets across enricher chains (including fresh `InternalEvent` replacements and pre-existing `_provenance_targets`).

### Security & Hardening
- **Fail-Closed Provenance & Delivery Concurrency (`core/state.py`, `core/app.py`, `studio_routes.py`):**
  - Non-admin history and delivery views/actions fail closed on `NULL`/empty `campaign_id` or missing `targets_json`; unknown-formatter and event-copy errors always record campaign and target provenance.
  - Enforced optimistic concurrency (`expected_seq`, `expected_status`, `expected_lease_generation`) on retry and dismiss operations, returning HTTP 409 without disclosing replacement payloads on cross-campaign coalescing, post-send readback races, status-only changes, or concurrent dismiss+purge.
  - Marked template-budget dead letters (and migrated legacy 2-key rows) as non-retryable (`extensions.non_retryable=True`) with defense-in-depth guards in `send_claimed()`; retrying returns HTTP 400 without invoking sinks while dismissal remains allowed.
- **Scheduler, Buffer Recovery & Pack Rollback Reliability (`core/scheduler.py`, `core/app.py`, `core/templates.py`):**
  - Added per-route FIFO continuation queues, snapshot upper bounds, dynamic batch bisection with chunked deletions, deferred debounce re-arming, disabled-campaign & `auto_post=False` row retention, `poll_targets` & `allow_targetless` fingerprint parity (with v6/legacy upgrade compatibility), strict `per_event` batch caps, and strict `top_list` dict key length enforcement.
  - Preserved `.uninstall_tmp/` staging directories when `uninstall_pack` reload and restore moves both fail, preventing loss of the only pack copy.
  - Eliminated raw malformed JSON input exposure in buffer validation warnings (`_summarize_validation_error`).
- **Hardened Credential Redaction Grammar (`core/pipeline.py`):**
  - Redacts multiline separator/scheme spacing, escaped/unclosed malformed JSON strings, Base64-padded tokens (`secretToken=`, `ABtoken=`, `YWJjMTI=`, `YWJjMTI==`), colon-separated/nested `Token`/`Bearer`/`Basic` auth schemes, and quoted generic-key assignments with whitespace after `=` while preserving non-sensitive JSON fields (`"safe": "keep"`) and diagnostic suffixes (`done`, `host=example.com`).
- **Verification:** Passed independent read-only Codex CLI review (`VERDICT: PASS`, `P0=0, P1=0, P2=0, P3=0`), 376 Python tests, 48 Web Studio Vitest tests, Ruff lint, both built-in `verify-pack` checks, and 8/8 CI jobs across Ubuntu and Windows (Python 3.11–3.13), frontend, and Docker.

---

## [3.2.0] - 2026-12-26

### Added
- **Live Server-Sent Events (SSE) Studio Stream (`core/stream.py`, `GET /api/v1/stream`, `web/src/sse.ts`):**
  - Replaced aggressive fixed-interval Studio polling with an authenticated, per-principal SSE stream (`EventStreamHub`) delivering real-time `connected`, `event`, and `refresh` frames to **Dashboard** (`DashboardView.tsx`) and **Raw Event Inspector** (`EventsView.tsx`), with jittered exponential backoff, 45s idle watchdog, and automatic polling fallback.
  - Enforced strict RBAC & principal binding: `Role.OPERATOR` / `Role.ADMIN` receive live raw event payloads and `GET /api/v1/samples`, while `Role.MEMBER` receives `can_view_events: false` and status/refresh notifications without raw payload exposure; live connections automatically re-verify credentials and revoke raw payloads on downgrade or expiration.
- **1-Click Pack Rollback & Automatic Backup Snapshots (`core/app.py`, `core/packs.py`, `POST /api/v1/packs/{pack_id}/rollback`, `edbridge rollback-pack`):**
  - Automatically snapshots the previously installed `.ebpack` archive (preserving SHA-256 metadata and ownership markers) into an isolated backup store before upgrading a pack, enabling atomic 1-click rollback via **Web Studio → Packs & Clients**, REST API, or CLI (`edbridge rollback-pack <pack_id>`).
  - Hardened install/upgrade/rollback/uninstall lifecycle with pre-start archive verification, symlink/path containment guards, automatic rollback on reload failure, and clean module/plugin teardown.
- **Runtime `min_core_version` Compatibility Enforcement (`core/pack_catalog.py`, `core/packs.py`, `core/updates.py`):**
  - Enforced Bridge Pack `min_core_version` compatibility across catalog browsing, update checks, archive inspection, single/batch installation, and runtime loading, with unified SemVer + PEP 440 prerelease version ordering and clear compatibility badges/warnings in **Packs & Clients** and **Pack Onboarding**.
- **Lazy Web Studio Route & Editor Code Splitting (`web/src/App.tsx`):**
  - Converted heavy Web Studio views (including TipTap Report Builder, Raw Event Inspector, Config, Packs, Campaigns, Routes, and AI Assistant) to `React.lazy()` + `Suspense` chunks, cutting initial shell bundle size and speeding up Studio load times.
- **PyPI Trusted Publishing (OIDC) Release Job (`.github/workflows/release.yml`):**
  - Added gated `publish-pypi` workflow job (via `vars.ENABLE_PYPI_PUBLISH == 'true'` or manual `workflow_dispatch`) that verifies `pyproject.toml`, `__init__.py`, and git tag parity, builds the Core sdist and wheel with embedded Web Studio assets, runs `twine check`, and publishes via PyPI OIDC.

### Security & Hardening
- Unified request/stream authentication sequencing in `EventsView.tsx` (splitting session authentication vs. raw-event authorization watermarks, deduplicating live events by `(source_id, target_id, event_id)`, protecting against `Object.prototype` key collisions, and bounding stream reauthentication).
- Verified end-to-end across 364 Python tests and 40 Web Studio Vitest suites with full Ruff, TypeScript, and Vite production build checks.

---

## [3.1.0] - 2026-12-24

### Added
- **Post-Install Guided Quick Setup (`PostInstallSetupPanel.tsx`, `/api/v1/setup/pack-context`, `/api/v1/setup/apply`):**
  - Domain-agnostic post-install wizard shown automatically right after installing a Bridge Pack during onboarding and available anytime via **Packs & Clients → Quick Setup**.
  - Atomically persists plugin `setup_contributions()` credentials to `.env` (seeding `bootstrap_config()` for newly installed pack plugins), imports starter recipes with automatic destination binding, and surfaces companion downloads + personal config generation in one flow.
  - Upgraded `edbridge-devops` (`0.2.0`) with optional `setup_fields` & `setup_contributions()` for webhook/secret quick setup.
- **Opt-In Background Update Badge (`core/updates.py`, `/api/v1/updates/status`, `/api/v1/updates/check`):**
  - Strictly **off by default** (`app.update_check_enabled: false`, zero phone-home) with configurable interval (`1`–`168`h, default `24`h) and `app.core_release_check_url` under **Configuration → Security & Network**.
  - Enforces outbound SSRF policy, caps metadata reads (512 KiB), ignores drafts/prereleases, strips non-`http(s)` release links, caches results in SQLite, and reconciles live installed Core + Pack versions automatically when upgraded or uninstalled.
  - Surfaces sidebar update count badges on **Packs & Clients** and Core release badges on **Configuration**, plus a **Core Update** banner with release notes link and unified **Check Updates** action in **Packs & Clients**.
- **Multi-Arch GHCR Docker Images (`ghcr.io/10-bones/edbridge`) & Live CI Docker Smoke Test:**
  - Added `publish-docker` job to `.github/workflows/release.yml` publishing `linux/amd64` and `linux/arm64` images with SBOM + provenance attestations and semver/latest tags on every `v*` tag.
  - Added live `docker` CI job (`.github/workflows/ci.yml`) that builds the image, boots a container in `remote` mode, verifies UID `1000` and Pure Core (`discover_entrypoint_packs() == []`), probes `/api/v1/auth/status`, and checks the Web Studio bundle.

### Changed / Fixed
- **Pure Core Docker Image Alignment:** Removed pre-baked `packages/edbridge-elite` from `Dockerfile` so Docker containers ship Pure Core matching `EDBridge-win64.zip` and `v3.x` docs; upgraded web build stage to `node:22-alpine`, pinned non-root UID/GID `1000`, pre-created `/data/packs` and `/data/plugins`, added a stdlib Python `/api/v1/auth/status` `HEALTHCHECK`, cleaned `.dockerignore`, and updated `docker-compose.yml` to pull `ghcr.io/10-bones/edbridge:${EDBRIDGE_VERSION:-latest}`.
- **Onboarding Visual Guide:** Verified live `v3.0.0` `EDBridge-win64.zip` Pure Core launch + catalog install end-to-end and embedded `docs/images/studio-pack-onboarding.png` across `README.md` and `docs/user_guide.md`.

---

## [3.0.0] - 2026-12-23

### Changed (Breaking / Architecture)
- **Pure Domain-Neutral Core Default:** `src/edbridge/plugins/` now ships strictly the 6 universal Core connectors (`discord`, `email_smtp`, `generic_webhook`, `http_json`, `ntfy`, `twilio_sms`). `EDBridge-win64.zip` and source installs launch as Pure Core without pre-bundled Elite Dangerous plugins; install `elite_dangerous` directly from the guided Pack Store or via `edbridge install-pack elite_dangerous --trust-official-key`.
- **Self-Contained `edbridge-elite` Bridge Pack (`0.3.0`):** Moved all four Elite Dangerous plugins (`elite_dangerous`, `raven_colonial`, `inara`, `edsm`) into `packages/edbridge-elite/src/edbridge_elite/pack/server/plugins/` with relative imports so `edbridge-elite.ebpack` installs and updates independently of Core releases (`edbridge[elite]` now requires `edbridge-elite>=0.3.0`).

### Added
- **Guided First-Run Pack Store Onboarding (`PackOnboardingView.tsx`):**
  - On a fresh Pure Core install (0 packs, not dismissed), Web Studio presents **Welcome — Choose Your Bridge Packs** for admins: auto-loads the default signed catalog, exposes an unchecked explicit opt-in control for trusting the official Ed25519 key (zero implicit trust), supports multi-pack batch installation with retry & safe zero-installed escape paths, offline URL/local `.ebpack` upload fallback, and persisted **Skip — Use Core Only** (`POST /api/v1/packs/onboarding/dismiss`).
  - Added Pure Core **Browse Pack Store** Dashboard callout when no packs are installed.
- **Multi-File Zero-`.pyc` Pack Loader (`src/edbridge/core/registry.py`):**
  - Added singleton `_PackSourceOnlyFinder` for multi-file pack packages (`server/plugins/<pkg>/__init__.py:<Class>`): resolves relative submodule imports with **zero `.pyc`/`__pycache__`** bytecode written to disk, enforces symlink & path-containment guards, and evicts/unregisters module subtrees on live reload, pack upgrade, and uninstall.
- **Catalog Install-by-ID, Batch Install & Pack Update Checks:**
  - Upgraded `edbridge install-pack` to accept catalog `pack_id`s directly alongside local `.ebpack` files and HTTPS URLs, with `--catalog-url` and `--trust-official-key` support.
  - Added `edbridge update-packs [--check] [--pack <id>] [--catalog-url ...]`, `POST /api/v1/packs/check-updates`, `POST /api/v1/packs/install-batch`, and automatic `update_available` badges + **Check Updates** UI in **Web Studio → Packs & Clients**.
  - Added atomic legacy unpacked directory (`packs/<pack_id>/`) → `<pack_id>.ebpack` upgrade with symlink protection and full rollback on failure.

### Security & Hardening
- Enforced `expected_pack_id` manifest matching on catalog-ID installs (`install_pack_by_id`), batch installs (`POST /api/v1/packs/install-batch`), and CLI pack updates (`edbridge update-packs`) so a catalog cannot substitute a different `pack_id` archive.
- Added Core wheel domain-hygiene and self-contained `edbridge-elite.ebpack` plugin assertions to `scripts/smoke_packaging.py`.

---

## [2.2.0] - 2026-12-23

### Added
- **Default Official Pack Catalog & Opt-In Official Key Trust:**
  - Pre-configured `app.pack_catalog_urls` to default to the official signed release catalog (`https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json`), while allowing explicit opt-out (`pack_catalog_urls: []` or editing via **Configuration → Security & Network**) for air-gapped deployments.
  - Added bundled official Ed25519 publisher key metadata (`ed25519:69396da87dc35bc0`) with **zero implicit trust** on startup, plus one-click admin opt-in via `POST /api/v1/security/trust-official-key`, Web Studio (**Packs & Clients** and **Configuration → Security & Network**), and CLI (`edbridge trust-key --official`).
- **WAL-Safe Backup/Restore & Secret-Scrubbed Diagnostics (`src/edbridge/core/backup.py`):**
  - Added online WAL-safe SQLite `.backup()` snapshot archives (`edbridge.db` + `config.yaml` + SHA-256 `backup-manifest.json`) with `.env` excluded by default (opt-in `--include-env` via CLI only; HTTP exports never include `.env`).
  - Added atomic restore with zip-slip/symlink/size guards, manifest SHA-256 validation, staging `PRAGMA integrity_check`, stale `-wal`/`-shm` cleanup, and `--inspect-only` / `--restore-env` / `--force` controls (`edbridge backup`, `edbridge restore`).
  - Added secret-scrubbed diagnostics JSON export (`edbridge diagnostics`, Admin `GET /api/v1/diagnostics/bundle`, and `POST /api/v1/backup/export` with one-click buttons in **Configuration → Security & Network**), redacting tokens, passwords, Bearer/Bot headers, URL userinfo, and Discord/Slack/Telegram webhook URLs.
- **Documentation & Web Studio Visual Tour:**
  - Added comprehensive end-user guide ([`docs/user_guide.md`](docs/user_guide.md)) and captured desktop Web Studio screenshots (`docs/images/studio-*.png`) embedded across `README.md` and `docs/user_guide.md`.

---

## [2.1.1] - 2026-12-22

### Added
- **Verified `external_message_id` Binding on Reconciliation (`EDB-W8-06`):** `POST /api/v1/deliveries/{id}/reconcile`, Web Studio Dashboard (`DashboardView.tsx`), and the AI Orchestrator `reconcile_delivery` tool now accept an optional validated single-segment `external_message_id` with `action: "mark_delivered"` to atomically bind `posted_messages` for future `update_or_create` PATCH updates (returning explicit `external_message_id_bound` status without clobbering newer delivered revisions).
- **Web Studio View-Level Test Coverage:** Added React 19 + Vitest component test suites for `DashboardView` (uncertain delivery reconciliation & `external_message_id` binding), `DiscordAppPanel` (64-hex Ed25519 validation & unsaved-changes guard), and `PacksPanel` (role gating & signed catalog browse).

### Fixed
- **Bounded Outbox Supersession Retention (`EDB-W8-07`):** `purge_finished_deliveries` and `prune_old_records` now protect only the single newest delivered row per `(destination_id, update_key)` when an older `uncertain` row exists, backed by a new composite index (`idx_delivery_outbox_key_status_seq`).
- **Disabled-Retry Live Claim Enforcement (`EDB-W8-08`):** Live duplicate submissions in `Pipeline._send_recorded` now pass `first_attempts_only=not self._retry_enabled` so previously attempted rows are never resent when `delivery_retry_enabled: false`.
- **Post-Commit Housekeeping Isolation (`EDB-W8-10`):** Wrapped post-commit outbox purges, count refreshes, and read-backs in best-effort helpers so transient SQLite errors after commit never mask already-committed deliveries or reconciliations.
- **Strict Discord 2xx ID Parsing & URL Encoding (`EDB-W8-11`):** Hardened `DiscordWebhookSink` and `DiscordAppSink` to handle non-object/non-scalar JSON bodies safely on HTTP 2xx without retrying and to URL-encode path segments on PATCH/channel endpoints.
- **CI & Packaging Modernization:** Bumped `pyproject.toml` `[build-system]` to `setuptools>=77.0.3` (PEP 639 license metadata), updated `scripts/smoke_packaging.py` to gate `--no-build-isolation` on local setuptools version, and upgraded GitHub Actions workflows to Node 24-native action versions (`checkout@v7`, `setup-node@v7`, `setup-python@v7`, `upload-artifact@v7`, `download-artifact@v8`, `softprops/action-gh-release@v3`).

---

## [2.1.0] - 2026-12-22

### Added
- **Outbox-First Single-Sender Delivery Architecture & Operator Reconciliation:**
  - Redesigned delivery execution around a single SQLite outbox (`delivery_outbox`) and single sender (`Pipeline.send_claimed`), eliminating legacy coordinator state, duplicate sends after reload, and blind crash-recovery reposts.
  - Added atomic buffered-batch consumption + outbox recording, strictly monotonic outbox sequencing (`outbox_sequence.next_seq`), automatic pending `update_or_create` coalescing, durable `Retry-After` tracking (`delivery_rate_limits`), and compact accepted idempotency retention (`accepted_idempotency_keys`) with seamless Wave 5/6 SQLite upgrades.
  - Introduced explicit `uncertain` delivery handling for ambiguous post-send transport failures, surfaced in Web Studio Dashboard, `POST /api/v1/deliveries/{id}/reconcile`, and the approval-gated AI Orchestrator `reconcile_delivery` tool (`resend` or `mark_delivered`).
- **Browser-First Discord Bot Settings Panel (`Configuration → Discord Bot`):**
  - Full Web Studio UI (`DiscordAppPanel.tsx`) and Admin REST API (`GET/PUT /api/v1/interfaces/discord-app`, `POST /api/v1/interfaces/discord-app/register-commands`) for configuring `gateway` vs `http` mode, Application ID, masked/`${ENV_VAR}` Bot Token, 64-hex Ed25519 Public Key, Guild IDs, slash command name, and visual **Discord Role → Route RBAC** mappings.
  - Live hot-reload of RBAC rules in Gateway mode without restarting the daemon, unsaved-changes guard before slash command registration, and `.env` persistence support (`env_updates`).
- **Interactive Action Buttons in Report Builder:**
  - Author `trigger_route`, `fire_timer`, and `link` Action Row buttons directly inside `ReportBuilderView.tsx` with pinned `{{field}}` chip insertion, inline URL/label validation, live Discord embed button preview, and automatic destination capability warnings when targeting non-action sinks (e.g., `discord.webhook`).
  - Extended `DestinationFormatSpec` with `supports_actions`, `max_actions`, and `max_action_label_chars`, plus automatic `custom_id` disambiguation (`#2`, `#3`, …) and invalid link URL filtering in `plugins/discord/embeds.py`.
- **Signed Community Pack Catalog (`pack-index.json` v1.0) & Install-by-URL:**
  - Published JSON Schema Draft 2020-12 [`schemas/pack-index-v1.0.json`](schemas/pack-index-v1.0.json) and `edbridge export-schema --kind pack-index`.
  - Added SSRF-safe, size-bounded remote catalog fetcher and `.ebpack` downloader (`src/edbridge/core/pack_catalog.py`), Ed25519 catalog signing/verification, `app.pack_catalog_urls`, Admin endpoints (`POST /api/v1/packs/catalog`, `/inspect-url`, `/install-url`), CLI URL install (`edbridge install-pack https://... --sha256 ...`), and a 3-mode **Upload / Install from URL / Browse Catalog** UI in `PacksPanel.tsx`.
- **Release & CI Pipeline Upgrades:**
  - Added `scripts/build_release_assets.py` to build deterministic, optionally Ed25519-signed `edbridge-elite.ebpack`, `edbridge-devops.ebpack`, `pack-index.json`, `edbridge-official.pub`, and `SHA256SUMS.txt` on tagged releases without mutating the git working tree.
  - Added byte-for-byte EDMC companion single-source-of-truth parity tests (`tests/plugins/test_edmc_plugin.py`) and updated `.github/workflows/ci.yml` and `.github/workflows/release.yml` to verify and ship both official packs.

### Security & Hardening
- Fixed `allow_all_routes_for_roles` RBAC privilege escalation so unmapped/roleless Discord users are denied, and restricted `/edbridge timers` listing & firing strictly to `admin_role_ids`.
- Routed all Discord Gateway WebSocket/HTTP callbacks and slash command registration requests through `safe_request()` (`OutboundNetworkPolicy` SSRF enforcement), added concurrent interaction dispatch, and implemented deferred ephemeral ACKs (`type: 5`) with webhook follow-up edits to prevent Discord's 3-second timeout.
- Enforced `mode == "http"` on `POST /discord/interactions` and 64-hex Ed25519 public key validation.
- Fixed `ConfigView.tsx` to pass `user` and `onPacksChanged` to `PacksPanel` so Admin pack management and live sidebar refresh work identically from both `Packs & Clients` and `Configuration → Packs & Companions`.

---

## [2.0.0] - 2026-12-20

### Added
- **Bridge Packs v1.0 & One-Click Pack Manager:** Portable `.ebpack` archives and PEP 621 entry-point packs (`schemas/bridge-pack-v1.0.json`), RFC 8032 Ed25519 pack-tree signing, CSP-sandboxed Studio tabs, immutable client companions with separate per-member config provisioning, starter recipe importer, and official `packages/edbridge-elite/` and `packages/edbridge-devops/` reference packs.
- **Discord App Sink & Interactive Bot Interface:** `discord.app` Bot API sink supporting message creation/PATCH updates and Action Row buttons, plus `interfaces/discord_app/` supporting outbound Gateway WebSocket and Ed25519-verified HTTP Interactions.
- **Isolated AI Assistant, Orchestrator & Skills Library (`src/edbridge/ai/`):** Optional local (Ollama, OpenAI-compatible) and cloud (Gemini, OpenAI, Anthropic) providers with RBAC tool loop, Pending Proposals approval workflow, and internal/pack-extensible `SKILL.md` Skills Library.
- **Pluggable Mail-Merge Report Builder & Distributed Plugin Runtime:** TipTap visual CommonMark editor with atomic `{{field}}` chips, manifest-driven `DestinationFormatSpec` gauges, subprocess HMAC JSON-RPC 2.0 workers, remote Standard Webhooks microservices (`edbridge serve-plugin`), pure domain-agnostic Core mode (`edbridge run --core-only`), and CI isolation guards.
