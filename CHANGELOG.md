# Changelog

All notable changes to **ED-Bridge** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [2.1.0] - 2026-12-21

### Added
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
