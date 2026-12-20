# Elite Dangerous Bridge Pack (`edbridge-elite`)

Official reference implementation of the published **Bridge Pack Format (v1.0)** (`bridge-pack.yaml`).

## What This Pack Bundles
- **Domain Overrides:** Sets Studio branding (`ED-Bridge`) and vocabulary (`Campaigns`, `Commanders`, `CMDR Name`, `EDMC`) over Core's domain-agnostic defaults.
- **Server-Side Resources:**
  - Plugins: `elite_dangerous`, `raven_colonial`, `inara`, `edsm`
  - Sandboxed Studio Tab: **Colonization Builds & Markets** (`server/studio/builds/index.html`), running in a strict CSP sandbox over the Studio `postMessage` API bridge.
- **Data-Side Resources:**
  - Immutable downloadable **EDMC Desktop Companion** (`data/companions/edmc/`) + separate per-commander config generator (`edbridge_config.json`).
  - Declared external artifacts & outbound API hosts (`ed_local_journal`, `raven_colonial_api`, `inara_api`, `edsm_api`).
  - Shared JSON Schema Draft 2020-12 event contracts (`data/schemas/`).
- **Starter Recipes:** Colonization status card & carrier haul digest (`recipes/`).

## Developer Usage
```bash
pip install -e ./packages/edbridge-elite
edbridge verify-pack packages/edbridge-elite/src/edbridge_elite/pack
edbridge build-pack packages/edbridge-elite/src/edbridge_elite/pack
```
