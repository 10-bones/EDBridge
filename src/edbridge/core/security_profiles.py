"""Tiered Security Profiles (`personal`, `shared`, `hardened`) over Core security knobs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from edbridge.core.config import BridgeConfig

SecurityProfileId = Literal["personal", "shared", "hardened"]
DEFAULT_HARDENED_AUDIT_LOG = "data/security-audit.jsonl"


@dataclass(frozen=True)
class SecurityProfileSpec:
    profile_id: SecurityProfileId
    name: str
    tagline: str
    audience: str
    auth_mode: Literal["local", "remote"]
    require_tls_for_remote_ingest: bool
    plugin_trust_mode: Literal["warn", "strict"]
    skill_trust_mode: Literal["verified", "all_enabled"]
    require_signed_bus: bool
    allow_private_networks: bool
    require_https_for_remote: bool
    block_link_local: bool
    enable_audit_log: bool = False
    enable_metrics: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "tagline": self.tagline,
            "audience": self.audience,
            "settings": {
                "auth_mode": self.auth_mode,
                "require_tls_for_remote_ingest": self.require_tls_for_remote_ingest,
                "plugin_trust_mode": self.plugin_trust_mode,
                "skill_trust_mode": self.skill_trust_mode,
                "require_signed_bus": self.require_signed_bus,
                "allow_private_networks": self.allow_private_networks,
                "require_https_for_remote": self.require_https_for_remote,
                "block_link_local": self.block_link_local,
                "enable_audit_log": self.enable_audit_log,
                "enable_metrics": self.enable_metrics,
            },
        }


SECURITY_PROFILES: dict[SecurityProfileId, SecurityProfileSpec] = {
    "personal": SecurityProfileSpec(
        profile_id="personal",
        name="Personal / Local Dev",
        tagline="Low-friction loopback setup for single-user desktop & local testing.",
        audience="Desktop users, localhost Matrix/Gotify testing, single-machine workflows.",
        auth_mode="local",
        require_tls_for_remote_ingest=False,
        plugin_trust_mode="warn",
        skill_trust_mode="verified",
        require_signed_bus=True,
        allow_private_networks=True,
        require_https_for_remote=False,
        block_link_local=True,
        enable_audit_log=False,
        enable_metrics=False,
    ),
    "shared": SecurityProfileSpec(
        profile_id="shared",
        name="Shared / Team Homelab",
        tagline="Standard HTTPS + login sessions + SSRF private-LAN blocking for teams.",
        audience="Self-hosted Docker/VPS servers, squadrons, and small teams behind HTTPS.",
        auth_mode="remote",
        require_tls_for_remote_ingest=True,
        plugin_trust_mode="warn",
        skill_trust_mode="verified",
        require_signed_bus=True,
        allow_private_networks=False,
        require_https_for_remote=True,
        block_link_local=True,
        enable_audit_log=False,
        enable_metrics=False,
    ),
    "hardened": SecurityProfileSpec(
        profile_id="hardened",
        name="Hardened / Production",
        tagline="Strict Ed25519 signed packs, HTTPS-only egress, audit logging & Prometheus.",
        audience="Production operators integrating Fail2ban, Loki/Wazuh SIEM, and Grafana.",
        auth_mode="remote",
        require_tls_for_remote_ingest=True,
        plugin_trust_mode="strict",
        skill_trust_mode="verified",
        require_signed_bus=True,
        allow_private_networks=False,
        require_https_for_remote=True,
        block_link_local=True,
        enable_audit_log=True,
        enable_metrics=True,
    ),
}


def get_security_profile(profile_id: str) -> SecurityProfileSpec:
    key = profile_id.strip().lower()
    if key not in SECURITY_PROFILES:
        valid = ", ".join(SECURITY_PROFILES.keys())
        raise ValueError(f"Unknown security profile '{profile_id}' (expected one of: {valid})")
    return SECURITY_PROFILES[key]  # type: ignore[index]


def detect_security_profile(cfg: BridgeConfig) -> str:
    """Detect which tiered preset matches the current effective config, or 'custom'."""
    eff_net = cfg.effective_network_policy()
    auth_mode = cfg.interfaces.http.auth_mode
    req_tls_ingest = bool(cfg.interfaces.http.require_tls_for_remote_ingest)
    plugin_trust = cfg.app.plugin_trust_mode
    skill_trust = cfg.ai.skill_trust_mode
    signed_bus = bool(cfg.app.require_signed_bus)
    allow_priv = bool(eff_net.allow_private_networks)
    req_https = bool(eff_net.require_https_for_remote)
    block_ll = bool(eff_net.block_link_local)
    has_audit = bool((cfg.app.security_audit_log_path or "").strip())
    has_metrics = bool(cfg.interfaces.http.metrics_enabled)

    # Check strictest first so hardened doesn't accidentally match shared
    for pid in ("hardened", "shared", "personal"):
        spec = SECURITY_PROFILES[pid]
        if (
            auth_mode == spec.auth_mode
            and req_tls_ingest == spec.require_tls_for_remote_ingest
            and plugin_trust == spec.plugin_trust_mode
            and skill_trust == spec.skill_trust_mode
            and signed_bus == spec.require_signed_bus
            and allow_priv == spec.allow_private_networks
            and req_https == spec.require_https_for_remote
            and block_ll == spec.block_link_local
        ):
            if pid == "hardened" and not (has_audit and has_metrics):
                continue
            return pid
    return "custom"


def list_security_profiles(cfg: BridgeConfig) -> dict[str, Any]:
    """Return active detected profile and metadata for all built-in tiers."""
    return {
        "active_profile": detect_security_profile(cfg),
        "profiles": [
            SECURITY_PROFILES[pid].to_summary_dict()
            for pid in ("personal", "shared", "hardened")
        ],
    }


def apply_security_profile_to_raw(
    raw: dict[str, Any],
    profile_id: str,
    *,
    keep_auth_mode: bool = False,
) -> SecurityProfileSpec:
    """Mutate a raw config.yaml dict in-place to apply the requested security tier."""
    spec = get_security_profile(profile_id)

    app_sec = raw.setdefault("app", {})
    net_sec = app_sec.setdefault("network", {})
    http_sec = raw.setdefault("interfaces", {}).setdefault("http", {})
    ai_sec = raw.setdefault("ai", {})

    if not keep_auth_mode:
        http_sec["auth_mode"] = spec.auth_mode
    http_sec["require_tls_for_remote_ingest"] = spec.require_tls_for_remote_ingest

    app_sec["plugin_trust_mode"] = spec.plugin_trust_mode
    app_sec["require_signed_bus"] = spec.require_signed_bus
    ai_sec["skill_trust_mode"] = spec.skill_trust_mode

    net_sec["allow_private_networks"] = spec.allow_private_networks
    net_sec["require_https_for_remote"] = spec.require_https_for_remote
    net_sec["block_link_local"] = spec.block_link_local

    if spec.enable_audit_log and not str(app_sec.get("security_audit_log_path") or "").strip():
        app_sec["security_audit_log_path"] = DEFAULT_HARDENED_AUDIT_LOG
    if spec.enable_metrics:
        http_sec["metrics_enabled"] = True

    return spec
