import React from "react";
import { Shield, ShieldCheck, ShieldAlert } from "lucide-react";

export interface SecurityProfileEntry {
  profile_id: "personal" | "shared" | "hardened";
  name: string;
  tagline: string;
  audience: string;
  settings: {
    auth_mode: string;
    require_tls_for_remote_ingest: boolean;
    plugin_trust_mode: string;
    skill_trust_mode: string;
    require_signed_bus: boolean;
    allow_private_networks: boolean;
    require_https_for_remote: boolean;
    block_link_local: boolean;
    enable_audit_log: boolean;
    enable_metrics: boolean;
  };
}

interface Props {
  activeProfile: string;
  profiles: SecurityProfileEntry[];
  applyingProfile: string | null;
  busy: boolean;
  keepAuthMode: boolean;
  onChangeKeepAuthMode: (v: boolean) => void;
  onApplyProfile: (profileId: "personal" | "shared" | "hardened") => void;
}

export const SecurityProfilesCard: React.FC<Props> = ({
  activeProfile,
  profiles,
  applyingProfile,
  busy,
  keepAuthMode,
  onChangeKeepAuthMode,
  onApplyProfile,
}) => {
  if (!profiles.length) return null;

  const badgeClass =
    activeProfile === "hardened"
      ? "b-ok"
      : activeProfile === "shared"
        ? "b-info"
        : activeProfile === "personal"
          ? "b-warn"
          : "";

  return (
    <div className="card" style={{ marginBottom: "0.9rem" }}>
      <div
        className="row-between"
        style={{ marginBottom: "0.5rem", gap: "0.5rem", flexWrap: "wrap" }}
      >
        <div className="row" style={{ gap: "0.45rem" }}>
          <ShieldCheck size={16} style={{ color: "var(--accent)" }} />
          <h2 style={{ margin: 0 }}>Security Profile Presets</h2>
        </div>
        <span id="active-security-profile-badge" className={`badge ${badgeClass}`}>
          Active: {activeProfile}
        </span>
      </div>
      <p className="muted" style={{ marginTop: 0, fontSize: "0.84rem" }}>
        Choose a baseline security tier matching how you deploy ED-Bridge. Every underlying setting
        below remains individually editable at any time.
      </p>
      <label className="check" style={{ marginBottom: "0.65rem", fontSize: "0.8rem" }}>
        <input
          id="profile-keep-auth-mode-toggle"
          type="checkbox"
          checked={keepAuthMode}
          disabled={busy}
          onChange={(e) => onChangeKeepAuthMode(e.target.checked)}
        />
        Keep current auth mode when applying a profile (useful before creating an admin user)
      </label>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))",
          gap: "0.7rem",
        }}
      >
        {profiles.map((prof) => {
          const isActive = activeProfile === prof.profile_id;
          const Icon =
            prof.profile_id === "hardened"
              ? ShieldCheck
              : prof.profile_id === "shared"
                ? Shield
                : ShieldAlert;
          return (
            <div
              key={prof.profile_id}
              style={{
                border: isActive ? "1px solid var(--accent)" : "1px solid var(--border)",
                borderRadius: 6,
                padding: "0.7rem 0.8rem",
                background: "var(--bg)",
                display: "flex",
                flexDirection: "column",
                justifyContent: "space-between",
                gap: "0.55rem",
              }}
            >
              <div>
                <div className="row-between" style={{ gap: 6, marginBottom: 4 }}>
                  <span className="row" style={{ gap: 5, fontWeight: 600, fontSize: "0.88rem" }}>
                    <Icon size={14} style={{ color: "var(--accent)" }} />
                    {prof.name}
                  </span>
                  {isActive && <span className="badge b-ok">Active</span>}
                </div>
                <p className="muted" style={{ fontSize: "0.78rem", margin: "0 0 0.45rem" }}>
                  {prof.tagline}
                </p>
                <div className="row" style={{ gap: 4, flexWrap: "wrap", fontSize: "0.7rem" }}>
                  <span className="tag">auth: {prof.settings.auth_mode}</span>
                  <span className="tag">trust: {prof.settings.plugin_trust_mode}</span>
                  <span className="tag">
                    LAN: {prof.settings.allow_private_networks ? "allow" : "block"}
                  </span>
                  {prof.settings.require_https_for_remote && (
                    <span className="tag">HTTPS egress</span>
                  )}
                  {prof.settings.enable_audit_log && <span className="tag">JSONL audit</span>}
                  {prof.settings.enable_metrics && <span className="tag">/metrics</span>}
                </div>
              </div>
              <button
                id={`apply-profile-${prof.profile_id}-btn`}
                type="button"
                className={isActive ? "sm" : "primary sm"}
                disabled={busy || isActive}
                onClick={() => onApplyProfile(prof.profile_id)}
              >
                {applyingProfile === prof.profile_id
                  ? "Applying..."
                  : isActive
                    ? "Currently Active"
                    : `Apply ${prof.profile_id}`}
              </button>
            </div>
          );
        })}
      </div>
    </div>
  );
};
