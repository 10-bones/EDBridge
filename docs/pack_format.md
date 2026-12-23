# Bridge Pack Format Specification (v1.0)

The **Bridge Pack** format (`bridge-pack.yaml`, `api_version: "1.0"`) is an open, JSON-Schema-validated, Ed25519-signable package specification for distributing related **server-side** and **data-side** integrations on top of ED-Bridge Core.

Instead of hardcoding domain logic into Core or forcing users to wire server plugins, UI tabs, and client relays separately, a Bridge Pack bundles the entire vertical slice into one verifiable unit:

- **Server-Side Resources:** Discrete `BridgePlugin` entries (in-process, subprocess, or remote JSON-RPC), CSP-sandboxed Studio tabs (`server/studio/`), pluggable editors, authorized AI playbooks (`server/skills/<id>/SKILL.md`), and starter recipes.
- **Data-Side / Client-Side Resources:** Immutable downloadable client companion plugins/agents (e.g., an EDMC desktop plugin), separate per-member provisioning templates, external artifact & outbound API host declarations, and shared JSON Schema event payload contracts.
- **Domain Overrides:** Studio branding (`app_title`, `subtitle`), UI vocabulary (`Workspace` → `Campaign`, `Member` → `Commander`, `Client` → `EDMC`), member profile schemas, and optional AI `assistant_context` — always overrideable by instance admins in `config.yaml`.

---

## Published JSON Schema (IDE Autocomplete & CI Validation)

The formal **JSON Schema Draft 2020-12** contract is committed at [`schemas/bridge-pack-v1.0.json`](../schemas/bridge-pack-v1.0.json) and can be regenerated at any time with:

```bash
edbridge export-schema --kind pack > bridge-pack-v1.0.json
```

Add this comment at the top of `bridge-pack.yaml` for instant validation and autocomplete in VS Code / JetBrains:

```yaml
# yaml-language-server: $schema=https://edbridge.dev/schemas/bridge-pack/v1.0.json
api_version: "1.0"
```

---

## Standard Pack Directory Layout

```text
my-domain-pack/
├── bridge-pack.yaml             # Required pack manifest (v1.0)
├── bridge-pack.sig.json         # Optional RFC 8032 Ed25519 signature over the full tree
├── pyproject.toml               # Optional PEP 621 wrapper (entry-point: edbridge.packs)
├── server/
│   ├── plugins/
│   │   ├── <single>/plugin.py   # Single-file BridgePlugin module
│   │   └── <pkg>/__init__.py    # Multi-file Python package with relative submodule imports
│   ├── studio/<tab>/index.html  # Sandboxed Studio UI assets (CSP-isolated iframe)
│   └── skills/<id>/SKILL.md     # Authorized domain AI skills (YAML frontmatter + Markdown)
├── data/
│   ├── companions/<id>/         # Source directory packaged into immutable client downloads
│   ├── provisioning/*.tmpl      # Separate per-member config template
│   └── schemas/*.json           # Shared JSON Schema contracts for emitted events
└── recipes/*.yaml               # One-click starter templates and routes
```

---

## Distribution Modes

A Bridge Pack works identically in **both** distribution modes:

1. **PEP 621 Python Wheel (`pip install`):**
   Expose the pack root directory via `[project.entry-points."edbridge.packs"]`:
   ```toml
   [project.entry-points."edbridge.packs"]
   my_domain = "edbridge_pack_my_domain:get_pack_dir"
   ```
2. **Portable `.ebpack` Archive / Directory (Language-Agnostic):**
   Build a deterministic `.ebpack` archive with `edbridge build-pack` and drop it (or the unpacked directory) into the host's `packs/` directory—or install it directly from a signed catalog via Web Studio or `edbridge install-pack <pack_id>`.
   * **Multi-File Zero-`.pyc` Python Packages:** Server plugins declared as `server/plugins/<pkg>/__init__.py:<Class>` support relative submodule imports (`from .helper import ...`) loaded via Core's source-only `_PackSourceOnlyFinder`. Zero `.pyc`/`__pycache__` bytecode is ever written into the pack tree (preserving Ed25519 digests), symlinks escaping the pack root are blocked, and module subtrees are evicted cleanly on hot-reload or uninstall.
   * **Polyglot Support:** Non-Python developers can bundle subprocess binaries (`isolation: subprocess`) or remote HTTP RPC services (`isolation: remote`) alongside client companions with zero Python runtime code.

---

## Security & Trust Model

1. **Deterministic Tree Hashing & Unified Ed25519 Signing:**
   `edbridge sign-pack` computes a canonical SHA-256 digest over `bridge-pack.yaml` and every file under `server/`, `data/`, and `recipes/` (excluding `__pycache__`/`.pyc` and `bridge-pack.sig.json`) and signs it with an RFC 8032 Ed25519 key pinned via `edbridge trust-key`.
2. **Immutable Companion Archives + Separate Personal Config:**
   Client companion downloads (`GET /api/v1/packs/{pack_id}/companions/{companion_id}/download`) are packaged deterministically (sorted entries, fixed timestamps) and **never mutated** with user secrets, preserving byte-level SHA-256 verification (`X-EDBridge-Companion-SHA256`). Per-member connection details are generated separately (`POST .../config`).
3. **CSP-Sandboxed Studio Tabs (`edbridge.tab.*` Protocol):**
   Pack Studio tabs are served under `Content-Security-Policy: sandbox allow-scripts; connect-src 'none'; frame-ancestors 'self';` (opaque `null` origin) and communicate with Core Studio through a scoped `postMessage` bridge (`edbridge.tab.ready` → `edbridge.tab.init`, `edbridge.tab.api`, `edbridge.tab.notify`, `edbridge.tab.resize`). Sensitive endpoints (`/api/v1/auth/`, `/api/v1/users`, `/api/v1/security`, `/api/v1/config`, `/api/v1/ai`) are blocked from sandboxed tabs.
4. **Authorized AI Skills (`server.skills`) & Trust Gate:**
   Pack playbooks declared under `server.skills` must reside inside `server/skills/` (covered by `tree_sha256` and `bridge-pack.sig.json`) and are registered into the AI Skills Library under `<pack_id>:<skill_id>`. Under the default `ai.skill_trust_mode: "verified"`, only installed wheel entry-point packs or Ed25519-verified (`publisher_signed`) directory packs may contribute skills; tampered packs are always blocked. See [docs/ai_orchestrator.md](ai_orchestrator.md).
5. **Declared Outbound Artifacts:**
   External APIs in `data.artifacts[].allowed_hosts` are surfaced explicitly so operators have informed visibility before adding hosts to `OutboundNetworkPolicy`.

---

## Override Precedence

Branding and UI vocabulary resolve deterministically in three layers (later layers win):

1. **Core Defaults:** `Bridge Studio`, `Workspace` / `Workspaces`, `Member` / `Members`, `Client`.
2. **Enabled Bridge Packs:** Ordered by `(overrides.priority, pack_id)` — e.g. the official Elite Dangerous Pack (`packages/edbridge-elite/`) sets `ED-Bridge`, `Campaigns`, `Commanders`, `CMDR Name`, and `EDMC`.
3. **Instance Admin Config (`config.yaml`):** `app.branding` and `app.vocabulary` always take final precedence.

---

## Developer CLI Quickstart

```bash
# 1. Scaffold a complete pack (server plugin + sandboxed tab + client companion + schemas + recipe)
edbridge new-pack my_domain

# 2. Validate manifest, paths, companion archive, event schemas, and recipes
edbridge verify-pack packs/my_domain

# 3. Generate an Ed25519 publisher keypair & sign the entire pack tree
edbridge keygen --out keys/publisher.key.pem --pub keys/publisher.pub.pem
edbridge sign-pack packs/my_domain --key keys/publisher.key.pem --publisher "MyOrg Official"

# 4. Verify signature strictly and build a portable .ebpack archive
edbridge verify-pack packs/my_domain --strict --pub-key keys/publisher.pub.pem
edbridge build-pack packs/my_domain

# 5. Install from a signed catalog by pack_id, local .ebpack archive, or HTTPS URL
edbridge install-pack elite_dangerous --trust-official-key
edbridge install-pack dist/my_domain-0.1.0.ebpack
edbridge apply-recipe my_domain starter --destination discord_main

# 6. Check for and install updates from configured catalogs
edbridge update-packs --check
edbridge update-packs

# 7. List all discovered packs (installed wheels + packs/ directory)
edbridge packs
```

Administrators can also onboard packs on first launch via the guided **Welcome — Choose Your Bridge Packs** screen, or upload, inspect, install, update, uninstall, and import starter recipes directly in **Web Studio → Packs & Clients** (`POST /api/v1/packs/inspect`, `/install`, `/install-batch`, `/check-updates`, `/onboarding/dismiss`, `DELETE /api/v1/packs/{pack_id}`, `GET /api/v1/packs/{pack_id}/recipes/{recipe_id}`, `POST .../apply`).

See the official reference implementations in [`packages/edbridge-elite/`](../packages/edbridge-elite/) (Elite Dangerous) and [`packages/edbridge-devops/`](../packages/edbridge-devops/) (non-gaming DevOps & Service Ops).

---

## 9. Static Community Pack Catalogs (`pack-index.json` v1.0)

Any static web host (GitHub Releases, GitHub Pages, S3, or an internal HTTPS server) can publish a `pack-index.json` catalog conforming to [`schemas/pack-index-v1.0.json`](../schemas/pack-index-v1.0.json) (exportable via `edbridge export-schema --kind pack-index`).

* Each entry lists `pack_id`, `name`, `version`, `download_url` (absolute `https://` or relative to `pack-index.json`), optional `sha256`, and optional `key_id` (`ed25519:<16-hex>`).
* Catalog documents may carry an optional detached Ed25519 `signature` block signed with the maintainer's key (`sign_pack_index`).
* Operators can configure favorite catalog URLs in `app.pack_catalog_urls`, pick packs on first run in **Welcome — Choose Your Bridge Packs**, browse & upgrade packs in **Web Studio → Packs & Clients → Browse Catalog** / **Check Updates**, or install & update from the CLI via `edbridge install-pack <pack_id>`, `edbridge install-pack https://.../my-pack.ebpack --sha256 <digest>`, and `edbridge update-packs [--check]`.
* Every remote catalog fetch and `.ebpack` download enforces `app.network` SSRF rules (`safe_request`), bounded streaming response caps, SHA-256 verification, and `app.plugin_trust_mode` Ed25519 checks before activation.

