---
skill_id: edmc-setup
name: EDMC Client Companion & Telemetry Setup
description: Guide Commanders through installing the bundled EDBridge EDMC plugin, provisioning personal config, and verifying live Journal/Cargo ingest.
tags: [edmc, journal, cargo, telemetry, companion, client, ingest, commander, cmdr]
required_tools: [list_packs_and_plugins, inspect_configuration, get_system_status]
min_role: member
---

# EDMC Client Companion & Telemetry Setup

This skill is contributed by the official **Elite Dangerous Bridge Pack** (`elite_dangerous`).

## Onboarding Steps for Commanders
1. Open **Packs & Clients** in Web Studio and click **Download EDBridge.zip** under the **Elite Dangerous Pack** (`edmc_plugin` companion).
2. Extract `EDBridge.zip` into the EDMC `plugins/` folder so `plugins/EDBridge/load.py` exists.
3. Click **Generate Personal Config** in Web Studio to create a separate per-Commander `edmc-config.json` containing the server URL, `elite_dangerous.edmc` source ID, and scoped ingest token (the downloaded ZIP itself stays immutable and verifiable by SHA-256).
4. Restart EDMC and confirm telemetry arrives under **Event Inspector** (`ed.journal.*`, `ed.cargo.updated`).

## Troubleshooting
- If events are rejected, check `get_system_status` (`bus_rejected`) and verify the `elite_dangerous.edmc` target exists and has a matching `ingest_token`.
- Never ask a Commander to paste their raw `ingest_token` in chat; point them to **Generate Personal Config**.
