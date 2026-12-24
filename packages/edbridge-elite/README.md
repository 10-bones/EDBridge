# Elite Dangerous Bridge Pack (`edbridge-elite`)

Official **100% self-contained** reference implementation of the published **Bridge Pack Format (v1.0)** (`bridge-pack.yaml`, pack version `0.3.0+` for **ED-Bridge v3.0+**).

## What This Pack Bundles
- **Domain Overrides:** Sets Studio branding (`ED-Bridge`) and vocabulary (`Campaigns`, `Commanders`, `CMDR Name`, `EDMC`) over Core's domain-agnostic defaults.
- **Self-Contained Server-Side Resources:**
  - Multi-file Plugins (`server/plugins/`): `elite_dangerous`, `raven_colonial`, `inara`, and `edsm` — loaded directly from `edbridge-elite.ebpack` with zero `.pyc` bytecode written to disk, so the pack installs and updates independently of Core releases.
  - Sandboxed Studio Tab: **Colonization Builds & Markets** (`server/studio/builds/index.html`), running in a strict CSP sandbox over the Studio `postMessage` API bridge.
  - Authorized AI Skills (`server/skills/`): `colonization-ops` and `edmc-setup` (`SKILL.md` playbooks).
- **Data-Side Resources:**
  - Immutable downloadable **EDMC Desktop Companion** (`data/companions/edmc/`) + separate per-commander config generator (`edbridge_config.json`).
  - Declared external artifacts & outbound API hosts (`ed_local_journal`, `raven_colonial_api`, `inara_api`, `edsm_api`).
  - Shared JSON Schema Draft 2020-12 event contracts (`data/schemas/`).
- **Starter Recipes:** Colonization status card & carrier haul digest (`recipes/`).

## Installing & Updating
- **Web Studio (Recommended):** Select **Elite Dangerous Pack** in the first-run **Welcome — Choose Your Bridge Packs** screen or under **Packs & Clients → Browse Catalog** (use **Check Updates** for future releases).
- **CLI (Signed Official Catalog):**
  ```bash
  edbridge install-pack elite_dangerous --trust-official-key
  edbridge update-packs --check
  edbridge update-packs --pack elite_dangerous
  ```

## Developer Usage
```bash
pip install --no-deps -e ./packages/edbridge-elite
edbridge verify-pack packages/edbridge-elite/src/edbridge_elite/pack
edbridge build-pack packages/edbridge-elite/src/edbridge_elite/pack
```
