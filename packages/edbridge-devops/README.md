# edbridge-devops (Reference Non-Gaming Bridge Pack)

A complete, domain-agnostic reference **Bridge Pack (`bridge-pack.yaml` v1.0)** built on **ED-Bridge Core** for DevOps teams, SREs, and self-hosted operators.

## What This Pack Demonstrates

- **Server Plugin (`devops_ops`)**: HTTP health-check poller (`devops_ops.health_check`), CI/CD deployment & alert ingestor (`devops_ops.ci_relay`), and rich incident card formatter (`devops_ops.incident_card`) emitting interactive Discord App buttons.
- **Branding & Vocabulary Overrides**: Re-skins Studio as **OpsBridge** with `Service` / `Services` and `Engineer` / `Engineers` terminology — zero Core code changes.
- **Sandboxed Studio Tab**: Live `Service Health` panel (`server/studio/status_board/index.html`) rendered inside a strict CSP iframe.
- **AI Orchestrator Skill**: `incident-triage` (`server/skills/incident-triage/SKILL.md`) guiding the attached AI Assistant through outage triage and safe route triggers.
- **Client-Side Companion**: Immutable, SHA-256-verified stdlib-only `OpsBridgeCIRelay.zip` + separate per-pipeline `ci_relay_config.json` provisioning.
- **Starter Recipe**: `service_health_monitor` one-click template & timed route importer.

## Installing & Updating

Install directly from the official signed catalog in **Web Studio → Welcome / Packs & Clients**, or via CLI:

```bash
edbridge install-pack devops_ops --trust-official-key
edbridge apply-recipe devops_ops service_health_monitor
edbridge update-packs --check
```

## Developer Usage

Build and install a portable `.ebpack` archive locally:

```bash
edbridge verify-pack packages/edbridge-devops/src/edbridge_devops/pack
edbridge build-pack packages/edbridge-devops/src/edbridge_devops/pack --out dist/edbridge-devops.ebpack
edbridge install-pack dist/edbridge-devops.ebpack
edbridge apply-recipe devops_ops service_health_monitor
edbridge run --open
```
