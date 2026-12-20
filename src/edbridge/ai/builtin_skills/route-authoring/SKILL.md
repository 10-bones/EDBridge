---
skill_id: route-authoring
name: Route & Schedule Authoring
description: Design, validate, pause, resume, dry-run, and save event-driven, timed (cron/interval), or manual routes.
tags: [route, schedule, cron, interval, trigger, dry-run, pause, resume, automation, pipeline]
required_tools: [inspect_configuration, list_packs_and_plugins, trigger_route, save_route]
min_role: member
---

# Route & Schedule Authoring

Before proposing or drafting a route:

1. Call `inspect_configuration(section="all")` to verify existing `targets`, `destinations`, `destination_groups`, `templates`, and `routes`.
2. Ensure every referenced `formatter` exists (either a registered plugin formatter or `template.<template_id>` for mail-merge templates).
3. Ensure every referenced destination ID exists in `destinations` (or `destination_groups`).

## Route Modes
- **`event_driven`**: reacts to live `InternalEvent`s matching `filters.event_types`, `filters.has_traits`, or `filters.target_tags`. Supports `debounce_seconds` and `only_if_changed: true`.
- **`timed`**: runs on a `cron` expression (e.g. `"0 8 * * *"`) OR `interval_seconds` (never both). Use `action: "poll"` with `poll_targets` for periodic fetches, or `action: "digest"` to summarize buffered events.
- **`manual`**: triggered on-demand from Web Studio, CLI (`edbridge trigger <route_id>`), or the AI Orchestrator.

## Safety Practice
- Always suggest or propose `trigger_route(route_id=..., dry_run=true)` first when testing a new or modified route so operators can inspect the formatted output before sending live messages.
- When saving a route via `save_route`, verify that `mode`, `formatter`, and at least one destination or destination group are valid.
