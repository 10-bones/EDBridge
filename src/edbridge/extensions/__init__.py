"""Built-in pre-packaged Extension suites and Server Group packs.

Extensions live outside ``edbridge.core`` so the core engine remains 100% abstract
and domain-agnostic. Additional custom extensions can also be dropped into an
``extensions/`` folder as ``.yaml`` or ``.json`` files.
"""

from __future__ import annotations

from edbridge.core.extensions import (
    ExtensionDestinationPreset,
    ExtensionField,
    ExtensionFlag,
    ExtensionGroupPreset,
    ExtensionManifest,
    ExtensionPluginSpec,
    ExtensionTargetPreset,
)


def get_builtin_extensions() -> list[ExtensionManifest]:
    """Return official pre-packaged Extension suites (all components optional)."""
    return [
        _elite_dangerous_suite(),
        _gaming_servers_pack(),
        _personal_and_social_pack(),
    ]


def _elite_dangerous_suite() -> ExtensionManifest:
    return ExtensionManifest(
        extension_id="elite_dangerous_suite",
        name="Elite Dangerous Extension Suite",
        kind="game_suite",
        version="0.1.0",
        description=(
            "Pre-packaged Elite Dangerous setup with Local Game Journal & Companion JSON "
            "enabled by default, plus optional 1-click toggles for Inara, EDSM, "
            "Raven Colonial, and EDMC relay. Nothing is mandatory."
        ),
        tags=["game", "elite-dangerous", "journal", "colonisation", "starter"],
        default_plugins=[
            ExtensionPluginSpec(
                plugin_id="elite_dangerous",
                label="Elite Dangerous Game Journal & Ticks",
                description=(
                    "Auto-detects and watches Journal.*.log, Status.json, Cargo.json, "
                    "NavRoute.json, and Market.json in real time."
                ),
                enabled_by_default=True,
                mandatory=False,
                permissions=["timer.spawn", "event.publish", "state.read", "state.write"],
                settings={"weekly_tick_cron": "0 7 * * 4", "bgs_tick_poll_seconds": 900},
            ),
        ],
        optional_plugins=[
            ExtensionPluginSpec(
                plugin_id="raven_colonial",
                label="Raven Colonial",
                description=(
                    "Colonisation project progress, Fleet Carrier cargo, and closest markets."
                ),
                enabled_by_default=True,
                mandatory=False,
                permissions=["timer.spawn", "event.publish", "state.read", "state.write"],
                settings={
                    "api_key": "${RAVEN_COLONIAL_API_KEY:-}",
                    "poll_interval_seconds": 60,
                },
            ),
            ExtensionPluginSpec(
                plugin_id="inara",
                label="Inara",
                description="Commander profile, ranks, squadron, main ship, and Community Goals.",
                enabled_by_default=True,
                mandatory=False,
                permissions=["state.read", "state.write"],
                settings={
                    "api_key": "${INARA_API_KEY:-}",
                    "commander_name": "${ED_CMDR_NAME:-}",
                    "cache_ttl_seconds": 300,
                },
            ),
            ExtensionPluginSpec(
                plugin_id="edsm",
                label="EDSM (Elite Dangerous Star Map)",
                description=(
                    "Galactic star system info, factions, stations, traffic, and CMDR position."
                ),
                enabled_by_default=True,
                mandatory=False,
                permissions=["state.read", "state.write"],
                settings={
                    "api_key": "${EDSM_API_KEY:-}",
                    "commander_name": "${ED_CMDR_NAME:-}",
                    "include_factions": True,
                    "include_stations": True,
                    "include_traffic": True,
                    "cache_ttl_seconds": 300,
                },
            ),
        ],
        flags=[
            ExtensionFlag(
                key="enable_edmc_relay",
                label="Also scaffold an EDMC Remote Relay target",
                description=(
                    "Only needed if you run Elite Dangerous on a separate PC and forward "
                    "events via the EDMC companion plugin."
                ),
                default=False,
                for_plugin="elite_dangerous",
            ),
        ],
        inputs=[
            ExtensionField(
                key="cmdr_name",
                label="Commander Name",
                env_var="ED_CMDR_NAME",
                placeholder="e.g. Jameson",
                help_text="Shared across Raven Colonial, Inara, EDSM, and EDMC (optional).",
            ),
            ExtensionField(
                key="rc_api_key",
                label="Raven Colonial API Key (rcc-key)",
                env_var="RAVEN_COLONIAL_API_KEY",
                secret=True,
                placeholder="Optional — from ravencolonial.com/user",
                for_plugin="raven_colonial",
            ),
            ExtensionField(
                key="inara_api_key",
                label="Inara API Key",
                env_var="INARA_API_KEY",
                secret=True,
                placeholder="Optional — from inara.cz/elite/cmdr-settings-api/",
                for_plugin="inara",
            ),
            ExtensionField(
                key="edsm_api_key",
                label="EDSM API Key",
                env_var="EDSM_API_KEY",
                secret=True,
                placeholder="Optional — public system data works without a key",
                for_plugin="edsm",
            ),
        ],
        targets=[
            ExtensionTargetPreset(
                target_id="ed_edmc_relay",
                plugin="elite_dangerous.edmc",
                label="EDMC Remote Relay",
                description="Receives forwarded journal batches from EDMC over HTTP.",
                require_plugin="elite_dangerous",
                require_flag="enable_edmc_relay",
                require_inputs=["cmdr_name"],
                tags=["elite-dangerous", "edmc"],
                settings={
                    "cmdr": "${ED_CMDR_NAME}",
                    "ingest_token": "${EDBRIDGE_INGEST_TOKEN}",
                    "events": [
                        "ColonisationContribution",
                        "ColonisationConstructionDepot",
                        "Docked",
                        "FSDJump",
                        "CarrierJump",
                    ],
                },
            ),
            ExtensionTargetPreset(
                target_id="ed_raven_builds",
                plugin="raven_colonial.cmdr",
                label="Raven Colonial CMDR Builds",
                description="Tracks your active colonisation builds on Raven Colonial.",
                require_plugin="raven_colonial",
                require_inputs=["cmdr_name"],
                tags=["elite-dangerous", "colonisation"],
                settings={"cmdr": "${ED_CMDR_NAME}"},
            ),
        ],
        templates={
            "ed_colonisation_card": {
                "name": "ED Colonisation Delivery Card",
                "campaign_id": "ed_operations",
                "title": "🚀 {{progress.label}} — Colonisation Update",
                "body": (
                    "**CMDR {{actor.name}}** delivered to **{{location.name}}** "
                    "({{location.parent_name}}).\n"
                    "`{{progress.percent | progress_bar:14}}` **{{progress.percent | percent}}** "
                    "— **{{progress.remaining | number}}t** remaining"
                ),
                "severity": "success",
                "footer": "ED-Bridge • Elite Dangerous Extension",
                "fields": [
                    {
                        "name": "Delivered Cargo",
                        "value": "{{inventory.items | top_list:6}}",
                        "inline": False,
                    }
                ],
            },
            "ed_flight_log_card": {
                "name": "ED Flight & System Log",
                "campaign_id": "ed_operations",
                "title": "🛰️ {{data.StarSystem}} — Flight Update",
                "body": (
                    "**CMDR {{actor.name}}** arrived in **{{data.StarSystem}}**\n"
                    "{{#if context.edsm.system.information.allegiance}}"
                    "Allegiance: **{{context.edsm.system.information.allegiance}}** • "
                    "Economy: **{{context.edsm.system.information.economy}}** • "
                    "Pop: **{{context.edsm.system.information.population | compact}}**"
                    "{{/if}}"
                ),
                "severity": "info",
                "footer": "ED-Bridge • Elite Dangerous Extension",
                "fields": [],
            },
        },
        campaigns={
            "ed_operations": {
                "name": "Elite Dangerous Operations",
                "description": (
                    "Default campaign bundled by the Elite Dangerous Extension Suite."
                ),
                "enabled": True,
                "default_enrichers": ["ed_session", "edsm", "inara", "raven_colonial"],
                "templates": ["ed_colonisation_card", "ed_flight_log_card"],
                "tags": ["elite-dangerous", "gaming"],
            }
        },
    )


def _gaming_servers_pack() -> ExtensionManifest:
    return ExtensionManifest(
        extension_id="gaming_servers_pack",
        name="Discord & Gaming Servers Pack",
        kind="server_bundle",
        version="0.1.0",
        description=(
            "Pre-packaged destination bundle for Discord squad channels "
            "(Announcements, Hauling/Ops, Alerts) plus optional custom gaming bot webhook. "
            "Only channels where you supply a URL are created."
        ),
        tags=["servers", "discord", "gaming", "messaging"],
        default_plugins=[
            ExtensionPluginSpec(
                plugin_id="discord",
                label="Discord Webhooks",
                description="Rich embeds with POST/PATCH live-updating and rate-limit handling.",
                enabled_by_default=True,
                permissions=["state.read", "state.write"],
            ),
        ],
        optional_plugins=[
            ExtensionPluginSpec(
                plugin_id="generic_webhook",
                label="Generic JSON Webhook (Other Gaming Servers / Bots)",
                description=(
                    "Forwards normalized JSON cards to custom squad bots, Guilded/Revolt relays, "
                    "or community websites."
                ),
                enabled_by_default=True,
            ),
        ],
        inputs=[
            ExtensionField(
                key="discord_announcements_url",
                label="Discord #announcements Webhook URL",
                env_var="DISCORD_ANNOUNCEMENTS_WEBHOOK",
                secret=True,
                placeholder="https://discord.com/api/webhooks/...",
                for_plugin="discord",
            ),
            ExtensionField(
                key="discord_ops_url",
                label="Discord #ops / #hauling Webhook URL",
                env_var="DISCORD_OPS_WEBHOOK",
                secret=True,
                placeholder="Optional — separate channel for live cargo/ops updates",
                for_plugin="discord",
            ),
            ExtensionField(
                key="discord_alerts_url",
                label="Discord #alerts Webhook URL",
                env_var="DISCORD_ALERTS_WEBHOOK",
                secret=True,
                placeholder="Optional — dedicated alert channel",
                for_plugin="discord",
            ),
            ExtensionField(
                key="custom_bot_webhook_url",
                label="Other Gaming Server / Custom Bot Webhook URL",
                env_var="CUSTOM_GAMING_WEBHOOK_URL",
                secret=True,
                placeholder="Optional — any JSON HTTP webhook receiver",
                for_plugin="generic_webhook",
            ),
        ],
        destinations=[
            ExtensionDestinationPreset(
                destination_id="discord_announcements",
                plugin="discord.webhook",
                category="messaging",
                label="Discord #announcements",
                require_plugin="discord",
                require_inputs=["discord_announcements_url"],
                settings={
                    "webhook_url": "${DISCORD_ANNOUNCEMENTS_WEBHOOK}",
                    "username": "ED-Bridge",
                },
            ),
            ExtensionDestinationPreset(
                destination_id="discord_ops",
                plugin="discord.webhook",
                category="messaging",
                label="Discord #ops",
                require_plugin="discord",
                require_inputs=["discord_ops_url"],
                settings={
                    "webhook_url": "${DISCORD_OPS_WEBHOOK}",
                    "username": "ED-Bridge Ops",
                },
            ),
            ExtensionDestinationPreset(
                destination_id="discord_alerts",
                plugin="discord.webhook",
                category="messaging",
                label="Discord #alerts",
                require_plugin="discord",
                require_inputs=["discord_alerts_url"],
                settings={
                    "webhook_url": "${DISCORD_ALERTS_WEBHOOK}",
                    "username": "ED-Bridge Alerts",
                },
            ),
            ExtensionDestinationPreset(
                destination_id="custom_gaming_webhook",
                plugin="webhook.generic",
                category="automation",
                label="Custom Gaming Server Webhook",
                require_plugin="generic_webhook",
                require_inputs=["custom_bot_webhook_url"],
                settings={"webhook_url": "${CUSTOM_GAMING_WEBHOOK_URL}"},
            ),
        ],
        destination_groups=[
            ExtensionGroupPreset(
                group_id="discord_squad_hub",
                name="Discord Squad Hub",
                category="messaging",
                description="All configured Discord squad channels bundled together.",
                destinations=["discord_announcements", "discord_ops", "discord_alerts"],
            ),
        ],
    )


def _personal_and_social_pack() -> ExtensionManifest:
    return ExtensionManifest(
        extension_id="personal_and_social_pack",
        name="Personal Devices, SMS & Social Relays Pack",
        kind="server_bundle",
        version="0.1.0",
        description=(
            "Pre-packaged personal alert & social relay bundle: zero-signup phone push via ntfy, "
            "optional Twilio SMS/MMS, optional SMTP digest email, and a generic webhook relay "
            "for social platforms (Bluesky/Mastodon/IFTTT/Make/Zapier)."
        ),
        tags=["servers", "personal_device", "sms", "social", "email"],
        default_plugins=[
            ExtensionPluginSpec(
                plugin_id="ntfy",
                label="ntfy Mobile & Desktop Push",
                description="Free, zero-signup push alerts to Android, iOS, and desktop.",
                enabled_by_default=True,
            ),
        ],
        optional_plugins=[
            ExtensionPluginSpec(
                plugin_id="twilio_sms",
                label="Twilio SMS / MMS",
                description="Carrier text alerts to one or more mobile numbers.",
                enabled_by_default=False,
            ),
            ExtensionPluginSpec(
                plugin_id="email_smtp",
                label="Email (SMTP)",
                description="HTML + plain-text scheduled digests.",
                enabled_by_default=False,
            ),
            ExtensionPluginSpec(
                plugin_id="generic_webhook",
                label="Social / Automation Webhook Relay",
                description="Push formatted posts + media URLs to social bridges or automations.",
                enabled_by_default=True,
            ),
        ],
        inputs=[
            ExtensionField(
                key="ntfy_topic",
                label="ntfy Topic Name",
                placeholder="e.g. edbridge-alerts-mysecret123",
                help_text="Subscribe to this same topic in the ntfy phone app or ntfy.sh.",
                for_plugin="ntfy",
            ),
            ExtensionField(
                key="ntfy_server",
                label="ntfy Server URL",
                default="https://ntfy.sh",
                placeholder="https://ntfy.sh",
                for_plugin="ntfy",
            ),
            ExtensionField(
                key="social_relay_url",
                label="Social / Automation Webhook URL",
                env_var="SOCIAL_RELAY_WEBHOOK_URL",
                secret=True,
                placeholder="Optional — Make / Zapier / IFTTT / custom social publisher",
                for_plugin="generic_webhook",
            ),
        ],
        destinations=[
            ExtensionDestinationPreset(
                destination_id="my_phone_ntfy",
                plugin="ntfy.push",
                category="personal_device",
                label="My Phone (ntfy)",
                require_plugin="ntfy",
                require_inputs=["ntfy_topic"],
                settings={
                    "server_url": "{{ntfy_server}}",
                    "topic": "{{ntfy_topic}}",
                },
            ),
            ExtensionDestinationPreset(
                destination_id="social_relay",
                plugin="webhook.generic",
                category="social",
                label="Social Media Relay Webhook",
                require_plugin="generic_webhook",
                require_inputs=["social_relay_url"],
                settings={"webhook_url": "${SOCIAL_RELAY_WEBHOOK_URL}"},
            ),
        ],
        destination_groups=[
            ExtensionGroupPreset(
                group_id="personal_alerts",
                name="Personal Alerts Bundle",
                category="personal_device",
                description="Personal device push & optional social relay bundle.",
                destinations=["my_phone_ntfy", "social_relay"],
            ),
        ],
    )
