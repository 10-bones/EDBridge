---
skill_id: colonization-ops
name: Elite Dangerous Colonization Operations
description: Coordinate Raven Colonial build targets, commodity hauls, fleet carrier supply runs, and live status boards.
tags: [colonization, raven, ravencolonial, build, carrier, haul, commodity, squadron, elite]
required_tools: [inspect_configuration, list_run_history, trigger_route]
min_role: member
---

# Elite Dangerous Colonization Operations

This skill is contributed by the official **Elite Dangerous Bridge Pack** (`elite_dangerous`).

## Workflow Guidelines
1. Call `inspect_configuration(section="targets")` to identify configured `raven_colonial.project`, `raven_colonial.system`, `raven_colonial.fc`, or `raven_colonial.cmdr` targets.
2. Use `raven_colonial.status` or `raven_colonial.digest` formatters (or mail-merge templates referencing `{{ data.progress_pct }}` and `{{ data.commodities_remaining }}`) for squadron status updates.
3. For living Discord status boards that update a single embed instead of spamming new posts, configure routes with `post_mode: "update_or_create"` and a stable `update_key` (e.g. `colonization_board:{{ target_id }}`).
4. Always propose a `trigger_route(..., dry_run=true)` preview before running a live squadron-wide broadcast.
5. Remind Commanders they can inspect active builds and nearest markets live in the sandboxed **Colonization Builds** tab.
