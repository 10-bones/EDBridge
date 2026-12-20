---
id: incident-triage
name: Incident Triage & Service Health Playbook
description: Triage unhealthy HTTP service probes, failed CI deployments, and dead-letter notifications.
tags:
  - devops
  - sre
  - triage
  - health-check
required_tools:
  - get_status
  - list_routes
  - list_delivery_outbox
  - trigger_route
min_role: operator
---

# Incident Triage Playbook

When an Engineer reports an outage, failed health check, or missing deployment alert:

1. Call `get_status` and `list_delivery_outbox` to verify whether alerts are backed up in pending retries or dead-letter queues.
2. Call `list_routes` to identify the relevant `devops_ops.health_check` or `devops_ops.ci_relay` route.
3. Recommend a `dry_run: true` check first before proposing a live `trigger_route` to re-run the health probe or re-broadcast an incident card.
4. Summarize status code, latency, and affected service clearly in your response.
