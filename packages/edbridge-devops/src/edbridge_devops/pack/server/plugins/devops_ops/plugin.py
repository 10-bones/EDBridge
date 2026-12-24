"""DevOps & Service Ops Bridge Pack server plugin."""

from __future__ import annotations

import time
from typing import Any

import aiohttp

from edbridge.core.events import (
    InternalEvent,
    MessageAction,
    MessageField,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.interfaces import (
    BridgePlugin,
    EventIngestor,
    MessageFormatter,
    TargetPoller,
)
from edbridge.core.manifest import (
    PluginManifest,
    PluginProvides,
    PluginStudioConfig,
    StudioSetupField,
)
from edbridge.core.net import safe_request
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target


class _ServiceHealthPoller(TargetPoller):
    def __init__(self, ctx: PluginContext, session: aiohttp.ClientSession) -> None:
        self._ctx = ctx
        self._session = session

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        url = str(target.settings.get("url") or "").strip()
        service_name = str(target.settings.get("service_name") or target.target_id)
        expected_status = int(target.settings.get("expected_status", 200))
        if not url:
            return []

        started = time.perf_counter()
        status_code = 0
        healthy = False
        error_msg = ""
        try:
            async with safe_request(
                self._session,
                "GET",
                url,
                policy=self._ctx.network_policy,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                status_code = resp.status
                healthy = status_code == expected_status
                if not healthy:
                    error_msg = f"Expected HTTP {expected_status}, got HTTP {status_code}"
        except Exception as exc:
            error_msg = str(exc)

        latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
        return [
            InternalEvent(
                event_type="devops.service.status",
                source_id="devops_ops.health_check",
                target_id=target.target_id,
                trigger_mode=TriggerMode.TIMED,
                traits={
                    "service": service_name,
                    "healthy": healthy,
                    "severity": "success" if healthy else "error",
                },
                data={
                    "service": service_name,
                    "url": url,
                    "healthy": healthy,
                    "status_code": status_code,
                    "expected_status": expected_status,
                    "latency_ms": latency_ms,
                    "error": error_msg,
                    "summary": (
                        f"{service_name} OK ({status_code} in {latency_ms}ms)"
                        if healthy
                        else f"{service_name} DEGRADED ({error_msg})"
                    ),
                },
            )
        ]


class _CiRelayIngestor(EventIngestor):
    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        raw_events = payload.get("events")
        items = raw_events if isinstance(raw_events, list) else [payload]
        accepted = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            service = str(item.get("service") or target.target_id)
            status = str(item.get("status") or "succeeded").lower()
            version = str(item.get("version") or "unknown")
            env_name = str(item.get("environment") or "production")
            kind = str(item.get("kind") or "deploy").lower()
            event_type = "devops.alert.fired" if kind == "alert" else "devops.deploy.completed"
            sev = "error" if status in ("failed", "error", "critical") else "success"
            ev = InternalEvent(
                event_type=event_type,
                source_id="devops_ops.ci_relay",
                target_id=target.target_id,
                trigger_mode=TriggerMode.EVENT_DRIVEN,
                traits={"service": service, "environment": env_name, "severity": sev},
                data={
                    "service": service,
                    "status": status,
                    "version": version,
                    "environment": env_name,
                    "actor": str(item.get("actor") or "ci"),
                    "message": str(item.get("message") or ""),
                    "summary": f"{service} {kind} {status} ({version} -> {env_name})",
                },
            )
            await self._ctx.bus.publish(ev)
            accepted += 1
        return {"ok": True, "accepted": accepted}


class _IncidentCardFormatter(MessageFormatter):
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        ev = event
        data = ev.data
        service = str(data.get("service") or ev.target_id or "service")
        sev = str(ev.traits.get("severity") or "info")
        if sev not in ("info", "success", "warning", "error"):
            sev = "info"

        fields: list[MessageField] = [
            MessageField(name="Service", value=service, inline=True),
        ]
        if "status_code" in data:
            fields.append(
                MessageField(name="HTTP Status", value=str(data.get("status_code")), inline=True)
            )
        if "latency_ms" in data:
            fields.append(
                MessageField(name="Latency", value=f"{data.get('latency_ms')} ms", inline=True)
            )
        if data.get("version"):
            fields.append(
                MessageField(name="Version", value=str(data.get("version")), inline=True)
            )
        if data.get("environment"):
            fields.append(
                MessageField(name="Environment", value=str(data.get("environment")), inline=True)
            )
        if data.get("error"):
            fields.append(MessageField(name="Error", value=str(data["error"]), inline=False))

        actions = [
            MessageAction(
                label="Re-check Health",
                action="trigger_route",
                ref="service_health_check",
                style="primary",
            )
        ]
        return [
            OutboundMessage(
                title=f"Service Ops: {data.get('summary') or service}",
                description=str(
                    data.get("message") or f"Event `{ev.event_type}` for **{service}**."
                ),
                fields=fields,
                severity=sev,  # type: ignore[arg-type]
                footer="OpsBridge • DevOps Service Ops Pack",
                actions=actions,
            )
        ]


class DevOpsMonitorPlugin(BridgePlugin):
    """Reference non-gaming plugin providing HTTP health probes and CI/CD relay ingestion."""

    plugin_id = "devops_ops"
    version = "0.2.0"
    description = (
        "HTTP service health-check poller, CI/CD relay ingestor, and incident card formatter."
    )
    default_permissions = (
        Permission.STATE_READ,
        Permission.STATE_WRITE,
        Permission.EVENT_PUBLISH,
        Permission.EVENT_INGEST,
    )
    manifest = PluginManifest(
        plugin_id="devops_ops",
        name="DevOps & Service Ops",
        version="0.2.0",
        description="Monitors HTTP service health endpoints and ingests CI/CD release events.",
        author="ED-Bridge Contributors",
        license="MIT",
        tags=["devops", "sre", "health-check", "ci-cd"],
        group="data_sources",
        required_permissions=[
            Permission.STATE_READ,
            Permission.STATE_WRITE,
            Permission.EVENT_PUBLISH,
            Permission.EVENT_INGEST,
        ],
        provides=PluginProvides(
            pollers=["devops_ops.health_check"],
            ingestors=["devops_ops.ci_relay"],
            formatters=["devops_ops.incident_card"],
        ),
        studio=PluginStudioConfig(
            setup_fields=[
                StudioSetupField(
                    key="service_health_url",
                    label="Service Health Check URL (optional)",
                    placeholder="https://status.example.org/healthz",
                    help_text="Creates a primary HTTP health probe target monitored on a schedule.",
                ),
                StudioSetupField(
                    key="service_name",
                    label="Primary Service Name (optional)",
                    placeholder="api-gateway",
                    help_text="Display name for the monitored service and CI/CD relay target.",
                ),
            ],
            post_setup_hint=(
                "Download OpsBridgeCIRelay.zip and ci_relay_config.json to push CI/CD release "
                "and alert events."
            ),
        ),
    )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._session: aiohttp.ClientSession | None = None
        self._poller: _ServiceHealthPoller | None = None
        self._ingestor: _CiRelayIngestor | None = None

    async def initialize(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self._poller = _ServiceHealthPoller(ctx, self._session)
        self._ingestor = _CiRelayIngestor(ctx)

    def register(self, registry: PluginRegistry) -> None:
        if self._poller is not None:
            registry.register_poller("devops_ops.health_check", self._poller)
        if self._ingestor is not None:
            registry.register_ingestor("devops_ops.ci_relay", self._ingestor)
        registry.register_formatter("devops_ops.incident_card", _IncidentCardFormatter())

    async def stop(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True, "plugin": self.plugin_id}

    def config_schemas(self) -> dict[str, Any]:
        return {
            "targets": {
                "devops_ops.health_check": {
                    "type": "object",
                    "title": "HTTP Service Health Probe",
                    "required": ["url"],
                    "properties": {
                        "service_name": {"type": "string", "title": "Service Name"},
                        "url": {"type": "string", "title": "Health Check URL"},
                        "expected_status": {
                            "type": "integer",
                            "title": "Expected HTTP Status",
                            "default": 200,
                        },
                    },
                },
                "devops_ops.ci_relay": {
                    "type": "object",
                    "title": "CI/CD Release Relay",
                    "required": ["ingest_token"],
                    "properties": {
                        "ingest_token": {
                            "type": "string",
                            "title": "Ingest Token",
                            "format": "password",
                        },
                    },
                },
            }
        }

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        url = str(answers.get("service_health_url") or "").strip()
        service_name = str(answers.get("service_name") or "").strip()
        if not url and not service_name:
            return {}
        out: dict[str, Any] = {}
        targets: dict[str, Any] = {}
        if url:
            targets["primary_service"] = {
                "plugin": "devops_ops.health_check",
                "enabled": True,
                "settings": {
                    "service_name": service_name or "primary-service",
                    "url": url,
                    "expected_status": 200,
                },
            }
        ingest_token = str(answers.get("ingest_token") or "").strip()
        if ingest_token:
            out["env"] = {"EDBRIDGE_INGEST_TOKEN": ingest_token}
            targets["ci_relay_main"] = {
                "plugin": "devops_ops.ci_relay",
                "enabled": True,
                "settings": {"ingest_token": "${EDBRIDGE_INGEST_TOKEN}"},
            }
        if targets:
            out["targets"] = targets
        return out
