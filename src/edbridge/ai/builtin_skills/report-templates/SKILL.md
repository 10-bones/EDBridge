---
skill_id: report-templates
name: Mail-Merge Report Templates
description: Draft and update destination-aware mail-merge report templates with placeholders, structured fields, and update-in-place keys.
tags: [template, report, mail-merge, format, markdown, embed, message, notification, card]
required_tools: [inspect_configuration, save_template]
min_role: member
---

# Mail-Merge Report Templates

ED-Bridge uses destination-agnostic `ReportTemplate` definitions (`formatter: template.<template_id>`) that adapt cleanly across messaging, email, SMS, push, and webhook sinks.

## Best Practices
1. Call `inspect_configuration(section="templates")` to see existing template conventions and field naming.
2. Use clean `{{ field.path }}` mail-merge placeholders referencing `InternalEvent.data`, `context`, or `traits` fields.
3. Keep `title` concise (< 100 chars) and put key metrics into structured `fields` (`name`, `value`, `inline: true`) so rich destinations render clean cards while plain/SMS destinations stay readable.
4. For living dashboards that update a single posted message in place, advise pairing the template with `post_mode: "update_or_create"` and a deterministic `update_key` on the route.
5. In `orchestrator_confirm` mode, use `save_template` to queue a validated template proposal that an administrator can review and apply with one click.
