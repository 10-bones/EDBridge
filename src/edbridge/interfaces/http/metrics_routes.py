"""Opt-in Prometheus Text Exposition Format 0.0.4 `/metrics` endpoint (zero extra deps)."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from edbridge import __version__
from edbridge.core.app import BridgeApp
from edbridge.core.auth import User
from edbridge.core.security_profiles import detect_security_profile
from edbridge.interfaces.http.auth import extract_bearer_token

ResolveUserFn = Callable[[web.Request], Awaitable[User | None]]


def _prom_escape_label(value: Any) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def render_prometheus_metrics(bridge: BridgeApp) -> str:
    """Render ED-Bridge runtime, outbox, and security telemetry in Prometheus 0.0.4 format."""
    status = bridge.get_status()
    cfg = bridge.config
    profile = detect_security_profile(cfg)
    counters = bridge.audit.snapshot_counters()

    lines: list[str] = [
        "# HELP edbridge_info Build and active security profile metadata for ED-Bridge.",
        "# TYPE edbridge_info gauge",
        (
            f'edbridge_info{{version="{_prom_escape_label(__version__)}",'
            f'auth_mode="{_prom_escape_label(cfg.interfaces.http.auth_mode)}",'
            f'security_profile="{_prom_escape_label(profile)}"}} 1'
        ),
        "# HELP edbridge_up Whether the ED-Bridge runtime is running (1 = up, 0 = down).",
        "# TYPE edbridge_up gauge",
        f"edbridge_up {1 if status.get('running') else 0}",
        "# HELP edbridge_uptime_seconds Seconds since ED-Bridge startup.",
        "# TYPE edbridge_uptime_seconds gauge",
        f"edbridge_uptime_seconds {float(status.get('uptime_seconds', 0.0)):.2f}",
        "# HELP edbridge_plugins_loaded Number of loaded server plugins.",
        "# TYPE edbridge_plugins_loaded gauge",
        f"edbridge_plugins_loaded {int(status.get('plugins', 0))}",
        "# HELP edbridge_packs_loaded Number of loaded Bridge Packs.",
        "# TYPE edbridge_packs_loaded gauge",
        f"edbridge_packs_loaded {len(bridge.packs.packs)}",
        "# HELP edbridge_targets_configured Number of registered data source targets.",
        "# TYPE edbridge_targets_configured gauge",
        f"edbridge_targets_configured {int(status.get('targets', 0))}",
        "# HELP edbridge_routes_configured Number of registered routes.",
        "# TYPE edbridge_routes_configured gauge",
        f"edbridge_routes_configured {int(status.get('routes', 0))}",
        "# HELP edbridge_active_timers Number of active Core timers.",
        "# TYPE edbridge_active_timers gauge",
        f"edbridge_active_timers {int(status.get('timers', 0))}",
        "# HELP edbridge_sse_clients_connected Active Web Studio SSE stream subscribers.",
        "# TYPE edbridge_sse_clients_connected gauge",
        f"edbridge_sse_clients_connected {int(bridge.stream_hub.subscriber_count)}",
        "# HELP edbridge_outbox_items Current number of delivery outbox items by status.",
        "# TYPE edbridge_outbox_items gauge",
        f'edbridge_outbox_items{{status="pending"}} {int(status.get("pending_retries", 0))}',
        f'edbridge_outbox_items{{status="dead_letter"}} {int(status.get("dead_letters", 0))}',
        (
            f'edbridge_outbox_items{{status="uncertain"}} '
            f'{int(status.get("uncertain_deliveries", 0))}'
        ),
        "# HELP edbridge_deliveries_sent_total Total outbound delivery attempts by outcome.",
        "# TYPE edbridge_deliveries_sent_total counter",
    ]

    delivery_counts: dict[str, int] = counters.get("delivery_outcomes") or {}
    for outcome in ("delivered", "failed", "uncertain"):
        lines.append(
            f'edbridge_deliveries_sent_total{{outcome="{outcome}"}} '
            f"{int(delivery_counts.get(outcome, 0))}"
        )

    lines.extend(
        [
            "# HELP edbridge_audit_log_errors_total Security audit log write errors.",
            "# TYPE edbridge_audit_log_errors_total counter",
            f"edbridge_audit_log_errors_total {int(counters.get('write_errors', 0))}",
            "# HELP edbridge_audit_log_dropped_total Security audit events dropped (full queue).",
            "# TYPE edbridge_audit_log_dropped_total counter",
            f"edbridge_audit_log_dropped_total {int(counters.get('dropped_events', 0))}",
            "# HELP edbridge_security_events_total Total security & audit events by type.",
            "# TYPE edbridge_security_events_total counter",
        ]
    )
    sec_counts: dict[tuple[str, str], int] = counters.get("security_events") or {}
    for (ev_name, ev_outcome), total in sorted(sec_counts.items()):
        lines.append(
            f'edbridge_security_events_total{{event="{_prom_escape_label(ev_name)}",'
            f'outcome="{_prom_escape_label(ev_outcome)}"}} {int(total)}'
        )

    return "\n".join(lines) + "\n"


def register_metrics_routes(
    app: web.Application,
    bridge: BridgeApp,
    *,
    resolve_user: ResolveUserFn,
) -> None:
    """Register the opt-in Prometheus `/metrics` endpoint."""

    async def handle_metrics(request: web.Request) -> web.Response:
        http_cfg = bridge.config.interfaces.http
        if not http_cfg.metrics_enabled:
            return web.Response(status=404, text="Metrics endpoint is disabled\n")

        authorized = False
        configured_tok = (http_cfg.metrics_token or "").strip()
        provided_tok = extract_bearer_token(request)
        if configured_tok and provided_tok:
            if secrets.compare_digest(configured_tok, provided_tok):
                authorized = True
            else:
                # Mismatched metrics bearer token must NOT fall through to local-admin
                api_tok = (http_cfg.api_token or "").strip()
                if api_tok and secrets.compare_digest(api_tok, provided_tok):
                    authorized = True
        else:
            user = await resolve_user(request)
            if user is not None and user.is_admin():
                authorized = True

        if not authorized:
            from edbridge.interfaces.http.studio_routes import resolve_client_ip

            bridge.audit.record(
                "metrics.unauthorized",
                outcome="failure",
                remote_ip=resolve_client_ip(request, http_cfg.trusted_proxies),
            )
            return web.Response(
                status=401,
                text="Unauthorized\n",
                headers={"WWW-Authenticate": "Bearer"},
            )

        await bridge.refresh_outbox_counts()
        body = render_prometheus_metrics(bridge)
        return web.Response(
            text=body,
            headers={
                "Content-Type": "text/plain; version=0.0.4; charset=utf-8",
                "Cache-Control": "no-store",
            },
        )

    app.router.add_get("/metrics", handle_metrics)
