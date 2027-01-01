import React from "react";
import { Activity, FileText, Lock } from "lucide-react";

interface Props {
  metricsEnabled: boolean;
  metricsTokenConfigured: boolean;
  metricsTokenInput: string;
  clearMetricsToken: boolean;
  auditLogPath: string;
  proxyAuthEnabled: boolean;
  proxyUserHeader: string;
  proxyGroupsHeader: string;
  proxyAdminGroups: string;
  proxyOperatorGroups: string;
  proxyDefaultRole: "none" | "member" | "operator";
  hasTrustedProxies: boolean;
  onChangeMetricsEnabled: (v: boolean) => void;
  onChangeMetricsTokenInput: (v: string) => void;
  onChangeClearMetricsToken: (v: boolean) => void;
  onChangeAuditLogPath: (v: string) => void;
  onChangeProxyAuthEnabled: (v: boolean) => void;
  onChangeProxyUserHeader: (v: string) => void;
  onChangeProxyGroupsHeader: (v: string) => void;
  onChangeProxyAdminGroups: (v: string) => void;
  onChangeProxyOperatorGroups: (v: string) => void;
  onChangeProxyDefaultRole: (v: "none" | "member" | "operator") => void;
}

export const SecurityIntegrationsCard: React.FC<Props> = ({
  metricsEnabled,
  metricsTokenConfigured,
  metricsTokenInput,
  clearMetricsToken,
  auditLogPath,
  proxyAuthEnabled,
  proxyUserHeader,
  proxyGroupsHeader,
  proxyAdminGroups,
  proxyOperatorGroups,
  proxyDefaultRole,
  hasTrustedProxies,
  onChangeMetricsEnabled,
  onChangeMetricsTokenInput,
  onChangeClearMetricsToken,
  onChangeAuditLogPath,
  onChangeProxyAuthEnabled,
  onChangeProxyUserHeader,
  onChangeProxyGroupsHeader,
  onChangeProxyAdminGroups,
  onChangeProxyOperatorGroups,
  onChangeProxyDefaultRole,
}) => (
  <div className="card" style={{ marginBottom: "0.9rem" }}>
    <div className="row" style={{ gap: "0.45rem", marginBottom: "0.45rem" }}>
      <Activity size={16} style={{ color: "var(--accent)" }} />
      <h2 style={{ margin: 0 }}>Open-Source Security &amp; Monitoring Integrations</h2>
    </div>
    <p className="muted" style={{ marginTop: 0, fontSize: "0.84rem" }}>
      Optional, zero-dependency hooks for Prometheus / Grafana, Fail2ban / Loki / Wazuh SIEM,
      Docker/Kubernetes file secrets (<code>{"${file:/run/secrets/...}"}</code>), and
      reverse-proxy SSO (Authelia, Authentik, Traefik, Caddy).
    </p>

    <div className="grid-2" style={{ gap: "0.85rem" }}>
      <div>
        <h3 style={{ marginTop: 0, fontSize: "0.88rem" }}>
          <Activity size={13} style={{ verticalAlign: "middle", marginRight: 4 }} />
          Prometheus Metrics (<code>GET /metrics</code>)
        </h3>
        <label className="check">
          <input
            id="metrics-enabled-toggle"
            type="checkbox"
            checked={metricsEnabled}
            onChange={(e) => onChangeMetricsEnabled(e.target.checked)}
          />
          Enable Prometheus exposition endpoint (<code>/metrics</code>)
        </label>
        <label className="field">
          <span>
            Dedicated Scrape Bearer Token{" "}
            {metricsTokenConfigured ? (
              <span className="badge b-ok" style={{ marginLeft: 4 }}>
                configured
              </span>
            ) : (
              <span className="muted">(optional — defaults to Admin auth)</span>
            )}
          </span>
          <input
            id="metrics-token-input"
            type="password"
            value={metricsTokenInput}
            onChange={(e) => {
              onChangeMetricsTokenInput(e.target.value);
              if (e.target.value) onChangeClearMetricsToken(false);
            }}
            placeholder={
              clearMetricsToken
                ? "Existing token will be cleared on save"
                : metricsTokenConfigured
                  ? "Leave blank to keep existing token"
                  : "Optional dedicated Prometheus bearer token"
            }
          />
        </label>
        {metricsTokenConfigured && (
          <label className="check" style={{ marginTop: "-0.3rem", marginBottom: "0.6rem" }}>
            <input
              type="checkbox"
              checked={clearMetricsToken}
              onChange={(e) => {
                onChangeClearMetricsToken(e.target.checked);
                if (e.target.checked) onChangeMetricsTokenInput("");
              }}
            />
            Clear saved metrics scrape token on save
          </label>
        )}

        <h3 style={{ marginTop: "0.75rem", fontSize: "0.88rem" }}>
          <FileText size={13} style={{ verticalAlign: "middle", marginRight: 4 }} />
          Structured Security Audit Log (JSONL)
        </h3>
        <label className="field" style={{ marginBottom: 0 }}>
          <span>Audit Log File Path (blank disables file output)</span>
          <input
            id="security-audit-log-input"
            value={auditLogPath}
            onChange={(e) => onChangeAuditLogPath(e.target.value)}
            placeholder="data/security-audit.jsonl"
          />
        </label>
        <p className="muted" style={{ fontSize: "0.76rem", margin: "0.3rem 0 0" }}>
          Emits secret-scrubbed JSONL events (<code>auth.login_failed</code>,{" "}
          <code>pack.installed</code>, <code>security.profile_applied</code>,{" "}
          <code>delivery.reconciled</code>) for Fail2ban, Promtail/Loki, or Wazuh.
        </p>
      </div>

      <div>
        <h3 style={{ marginTop: 0, fontSize: "0.88rem" }}>
          <Lock size={13} style={{ verticalAlign: "middle", marginRight: 4 }} />
          Trusted Reverse-Proxy SSO (Authelia / Authentik / Caddy)
        </h3>
        <label className="check">
          <input
            id="proxy-sso-enabled-toggle"
            type="checkbox"
            checked={proxyAuthEnabled}
            onChange={(e) => onChangeProxyAuthEnabled(e.target.checked)}
          />
          Trust identity headers from configured Trusted Reverse Proxies
        </label>
        {proxyAuthEnabled && !hasTrustedProxies && (
          <div className="warn-box" style={{ fontSize: "0.78rem", marginBottom: "0.55rem" }}>
            Fail-closed: add your reverse proxy IP/CIDR under <b>Trusted Reverse Proxies</b> above
            before proxy SSO headers will be accepted.
          </div>
        )}
        <div className="grid-2" style={{ gap: "0.5rem" }}>
          <label className="field">
            <span>User Header</span>
            <input
              id="proxy-user-header-input"
              value={proxyUserHeader}
              onChange={(e) => onChangeProxyUserHeader(e.target.value)}
              placeholder="Remote-User"
            />
          </label>
          <label className="field">
            <span>Groups Header</span>
            <input
              id="proxy-groups-header-input"
              value={proxyGroupsHeader}
              onChange={(e) => onChangeProxyGroupsHeader(e.target.value)}
              placeholder="Remote-Groups"
            />
          </label>
        </div>
        <div className="grid-2" style={{ gap: "0.5rem" }}>
          <label className="field">
            <span>Admin Groups (comma-separated)</span>
            <input
              id="proxy-admin-groups-input"
              value={proxyAdminGroups}
              onChange={(e) => onChangeProxyAdminGroups(e.target.value)}
              placeholder="edbridge-admins, admins"
            />
          </label>
          <label className="field">
            <span>Operator Groups (comma-separated)</span>
            <input
              id="proxy-operator-groups-input"
              value={proxyOperatorGroups}
              onChange={(e) => onChangeProxyOperatorGroups(e.target.value)}
              placeholder="edbridge-ops"
            />
          </label>
        </div>
        <label className="field" style={{ marginBottom: 0 }}>
          <span>Fallback Role for Authenticated Proxy Users Not in Any Group</span>
          <select
            id="proxy-default-role-select"
            value={proxyDefaultRole}
            onChange={(e) =>
              onChangeProxyDefaultRole(
                e.target.value as "none" | "member" | "operator",
              )
            }
          >
            <option value="none">none — reject unless matched by group or local user (fail-closed)</option>
            <option value="member">member — workspace member</option>
            <option value="operator">operator — operational controls</option>
          </select>
        </label>
      </div>
    </div>
  </div>
);
