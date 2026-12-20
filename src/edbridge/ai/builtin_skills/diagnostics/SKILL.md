---
skill_id: diagnostics
name: Bridge Diagnostics & Failure Triage
description: Diagnose failing routes, stalled timers, plugin alignment issues, and dead-letter delivery outbox items.
tags: [diagnostics, error, failure, dead-letter, outbox, health, debug, status, broken, stuck]
required_tools: [get_system_status, list_run_history, list_deliveries, list_packs_and_plugins]
min_role: member
---

# Bridge Diagnostics & Failure Triage

When a user asks why something failed, stopped sending, or looks unhealthy:

1. Call `get_system_status` first to check uptime, `pending_retries`, `dead_letters`, `bus_rejected`, and active timer count.
2. Call `list_run_history` (with `limit: 15` or a specific `route_id`) to identify recent `error` or `partial` runs and inspect exact error strings.
3. If `pending_retries > 0` or `dead_letters > 0`, call `list_deliveries(status="dead_letter")` to find failed destination deliveries and their HTTP/network error messages.
4. Call `list_packs_and_plugins` if a plugin or Bridge Pack appears missing, misaligned (`alignment_ok: false`), or blocked by trust mode (`strict`).

## Remediation Rules
- Summarize root causes clearly with exact IDs (`route_id`, `delivery_id`, `plugin_id`).
- If a dead-letter delivery looks transient (e.g. HTTP 5xx or timeout) and the user has `operator` or `admin` role, propose `retry_delivery(delivery_id=...)` rather than guessing.
- Never ask users to paste raw webhook URLs or API keys into chat; tell them to update `.env` or use Configuration -> Targets/Security.
