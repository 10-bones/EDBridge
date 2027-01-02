import React, { useEffect, useRef, useState } from "react";
import {
  Download,
  ExternalLink,
  FileArchive,
  FileJson,
  Globe,
  KeyRound,
  Plus,
  Save,
  Shield,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { api, apiBlob, type UpdateStatusResponse } from "../api";
import { useVocabulary } from "../vocabulary";
import {
  SecurityProfilesCard,
  type SecurityProfileEntry,
} from "./security/SecurityProfilesCard";
import { SecurityIntegrationsCard } from "./security/SecurityIntegrationsCard";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  onSaved?: () => void;
}

const parseLines = (raw: string): string[] =>
  raw
    .split(/[\r\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);

export const SecurityNetworkPanel: React.FC<Props> = ({ notify, onSaved }) => {
  const { t } = useVocabulary();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [authMode, setAuthMode] = useState<string>("local");
  const [effectivePrivate, setEffectivePrivate] = useState<boolean>(true);

  const [allowPrivate, setAllowPrivate] = useState<"auto" | "allow" | "block">("auto");
  const [blockLinkLocal, setBlockLinkLocal] = useState<boolean>(true);
  const [requireHttps, setRequireHttps] = useState<boolean>(false);
  const [maxRedirects, setMaxRedirects] = useState<number>(5);
  const [allowedHosts, setAllowedHosts] = useState<string>("");
  const [blockedHosts, setBlockedHosts] = useState<string>("");

  const [trustedProxies, setTrustedProxies] = useState<string>("");
  const [requireTlsIngest, setRequireTlsIngest] = useState<boolean>(true);
  const [pluginTrustMode, setPluginTrustMode] = useState<"warn" | "strict">("warn");
  const [requireSignedBus, setRequireSignedBus] = useState<boolean>(true);
  const [activeProfile, setActiveProfile] = useState<string>("custom");
  const [profiles, setProfiles] = useState<SecurityProfileEntry[]>([]);
  const [applyingProfile, setApplyingProfile] = useState<string | null>(null);
  const [keepAuthMode, setKeepAuthMode] = useState<boolean>(false);

  const [metricsEnabled, setMetricsEnabled] = useState<boolean>(false);
  const [metricsTokenConfigured, setMetricsTokenConfigured] = useState<boolean>(false);
  const [metricsTokenInput, setMetricsTokenInput] = useState<string>("");
  const [clearMetricsToken, setClearMetricsToken] = useState<boolean>(false);
  const [auditLogPath, setAuditLogPath] = useState<string>("");
  const [proxyAuthEnabled, setProxyAuthEnabled] = useState<boolean>(false);
  const [proxyUserHeader, setProxyUserHeader] = useState<string>("Remote-User");
  const [proxyGroupsHeader, setProxyGroupsHeader] = useState<string>("Remote-Groups");
  const [proxyAdminGroups, setProxyAdminGroups] = useState<string>("");
  const [proxyOperatorGroups, setProxyOperatorGroups] = useState<string>("");
  const [proxyDefaultRole, setProxyDefaultRole] = useState<"none" | "member" | "operator">("none");

  const [retryEnabled, setRetryEnabled] = useState<boolean>(true);
  const [retryMaxAttempts, setRetryMaxAttempts] = useState<number>(4);
  const [retryBackoff, setRetryBackoff] = useState<string>("30, 120, 600");
  const [packCatalogUrls, setPackCatalogUrls] = useState<string>("");
  const [updateCheckEnabled, setUpdateCheckEnabled] = useState<boolean>(false);
  const [updateCheckIntervalHours, setUpdateCheckIntervalHours] = useState<number>(24);
  const [coreReleaseCheckUrl, setCoreReleaseCheckUrl] = useState<string>("");
  const [updateStatus, setUpdateStatus] = useState<UpdateStatusResponse | null>(null);
  const [checkingUpdatesNow, setCheckingUpdatesNow] = useState<boolean>(false);

  const [publishers, setPublishers] = useState<any[]>([]);
  const [officialKey, setOfficialKey] = useState<{
    publisher: string;
    key_id: string;
    trusted: boolean;
  } | null>(null);
  const [trustingOfficial, setTrustingOfficial] = useState<boolean>(false);
  const [keyMutating, setKeyMutating] = useState<boolean>(false);
  const [downloadingBackup, setDownloadingBackup] = useState<boolean>(false);
  const [downloadingDiag, setDownloadingDiag] = useState<boolean>(false);
  const [newPubName, setNewPubName] = useState<string>("");
  const [newPubPem, setNewPubPem] = useState<string>("");
  const mountedRef = useRef<boolean>(true);
  const loadGenRef = useRef<number>(0);

  const load = async (suppress401 = false) => {
    const gen = ++loadGenRef.current;
    setLoading(true);
    try {
      const [data, upd] = await Promise.all([
        api("/api/v1/security"),
        api<UpdateStatusResponse>("/api/v1/updates/status").catch(() => null),
      ]);
      if (!mountedRef.current || loadGenRef.current !== gen) return;
      setAuthMode(data.auth_mode || "local");
      const net = data.network || {};
      const eff = data.effective_network || {};
      setEffectivePrivate(Boolean(eff.allow_private_networks));
      if (net.allow_private_networks === true) setAllowPrivate("allow");
      else if (net.allow_private_networks === false) setAllowPrivate("block");
      else setAllowPrivate("auto");
      setBlockLinkLocal(net.block_link_local !== false);
      setRequireHttps(Boolean(net.require_https_for_remote));
      setMaxRedirects(Number(net.max_redirects ?? 5));
      setAllowedHosts((net.allowed_hosts || []).join("\n"));
      setBlockedHosts((net.blocked_hosts || []).join("\n"));

      setTrustedProxies((data.trusted_proxies || []).join("\n"));
      setRequireTlsIngest(data.require_tls_for_remote_ingest !== false);
      setPluginTrustMode(data.plugin_trust_mode === "strict" ? "strict" : "warn");
      setRequireSignedBus(data.require_signed_bus !== false);

      if (data.security_profile) {
        setActiveProfile(String(data.security_profile.active_profile || "custom"));
        setProfiles(Array.isArray(data.security_profile.profiles) ? data.security_profile.profiles : []);
      }
      setMetricsEnabled(Boolean(data.metrics_enabled));
      setMetricsTokenConfigured(Boolean(data.metrics_token_configured));
      setMetricsTokenInput("");
      setClearMetricsToken(false);
      setAuditLogPath(String(data.security_audit_log_path || ""));
      setProxyAuthEnabled(Boolean(data.trusted_proxy_auth_enabled));
      setProxyUserHeader(String(data.trusted_proxy_user_header || "Remote-User"));
      setProxyGroupsHeader(String(data.trusted_proxy_groups_header || "Remote-Groups"));
      setProxyAdminGroups((data.trusted_proxy_admin_groups || []).join(", "));
      setProxyOperatorGroups((data.trusted_proxy_operator_groups || []).join(", "));
      const rawDefaultRole = String(data.trusted_proxy_default_role || "none");
      setProxyDefaultRole(
        rawDefaultRole === "member" || rawDefaultRole === "operator"
          ? rawDefaultRole
          : "none",
      );

      setRetryEnabled(data.delivery_retry_enabled !== false);
      setRetryMaxAttempts(Number(data.delivery_retry_max_attempts ?? 4));
      setRetryBackoff((data.delivery_retry_backoff_seconds || [30, 120, 600]).join(", "));
      setPackCatalogUrls((data.pack_catalog_urls || []).join("\n"));
      setUpdateCheckEnabled(Boolean(data.update_check_enabled));
      setUpdateCheckIntervalHours(Number(data.update_check_interval_hours ?? 24));
      setCoreReleaseCheckUrl(String(data.core_release_check_url ?? ""));
      if (upd && typeof upd === "object" && "core" in upd) {
        setUpdateStatus(upd);
      }

      setPublishers(data.trusted_publishers || []);
      setOfficialKey(data.official_publisher_key || null);
    } catch (err: any) {
      if (!mountedRef.current || loadGenRef.current !== gen) return;
      if (suppress401 && err?.status === 401) return;
      notify(err.message || "Failed to load security settings", true);
    } finally {
      if (mountedRef.current && loadGenRef.current === gen) {
        setLoading(false);
      }
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    void load();
    return () => {
      mountedRef.current = false;
      loadGenRef.current += 1;
    };
  }, []);

  const saveSecurity = async () => {
    const rawTokens = retryBackoff
      .split(/[,\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (rawTokens.length === 0) {
      return notify("Provide at least one positive retry backoff delay (seconds)", true);
    }
    const backoffNums: number[] = [];
    for (const tok of rawTokens) {
      const n = Number(tok);
      if (!Number.isFinite(n) || n < 1 || !Number.isInteger(n)) {
        return notify(`Invalid retry backoff delay '${tok}' (must be a positive whole number of seconds)`, true);
      }
      backoffNums.push(n);
    }
    if (!Number.isFinite(maxRedirects) || maxRedirects < 0 || maxRedirects > 20) {
      return notify("Max redirect hops must be between 0 and 20", true);
    }
    if (!Number.isFinite(retryMaxAttempts) || retryMaxAttempts < 1 || retryMaxAttempts > 20) {
      return notify("Max total attempts must be between 1 and 20", true);
    }
    if (
      !Number.isFinite(updateCheckIntervalHours) ||
      updateCheckIntervalHours < 1 ||
      updateCheckIntervalHours > 168
    ) {
      return notify("Update check interval must be between 1 and 168 hours", true);
    }
    setSaving(true);
    try {
      await api("/api/v1/security", {
        method: "PUT",
        body: JSON.stringify({
          plugin_trust_mode: pluginTrustMode,
          require_signed_bus: requireSignedBus,
          require_tls_for_remote_ingest: requireTlsIngest,
          trusted_proxies: parseLines(trustedProxies),
          security_audit_log_path: auditLogPath.trim(),
          metrics_enabled: metricsEnabled,
          ...(clearMetricsToken
            ? { clear_metrics_token: true }
            : metricsTokenInput.trim()
              ? { metrics_token: metricsTokenInput.trim() }
              : {}),
          trusted_proxy_auth_enabled: proxyAuthEnabled,
          trusted_proxy_user_header: proxyUserHeader.trim() || "Remote-User",
          trusted_proxy_groups_header: proxyGroupsHeader.trim() || "Remote-Groups",
          trusted_proxy_admin_groups: parseLines(proxyAdminGroups),
          trusted_proxy_operator_groups: parseLines(proxyOperatorGroups),
          trusted_proxy_default_role: proxyDefaultRole,
          delivery_retry_enabled: retryEnabled,
          delivery_retry_max_attempts: Math.max(1, Math.min(20, Math.round(retryMaxAttempts))),
          delivery_retry_backoff_seconds: backoffNums.map((n) => Math.round(n)),
          pack_catalog_urls: packCatalogUrls
            .split(/[\r\n]+/)
            .map((s) => s.trim())
            .filter(Boolean),
          update_check_enabled: updateCheckEnabled,
          update_check_interval_hours: Math.max(
            1,
            Math.min(168, Math.round(updateCheckIntervalHours)),
          ),
          core_release_check_url: coreReleaseCheckUrl.trim(),
          network: {
            allow_private_networks:
              allowPrivate === "auto" ? null : allowPrivate === "allow",
            block_link_local: blockLinkLocal,
            require_https_for_remote: requireHttps,
            max_redirects: Math.max(0, Math.min(20, Math.round(maxRedirects))),
            allowed_hosts: parseLines(allowedHosts),
            blocked_hosts: parseLines(blockedHosts),
          },
        }),
      });
      notify("Saved security & network policy and reloaded");
      await load();
      await onSaved?.();
    } catch (err: any) {
      notify(err.message || "Failed to save security settings", true);
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const applyProfile = async (profileId: "personal" | "shared" | "hardened") => {
    setApplyingProfile(profileId);
    try {
      const payload: Record<string, any> = { profile: profileId };
      if (keepAuthMode) payload.keep_auth_mode = true;
      const res = await api<{ applied_profile: string; active_profile: string }>(
        "/api/v1/security/profile",
        {
          method: "POST",
          body: JSON.stringify(payload),
        },
      );
      notify(`Applied '${res.applied_profile}' security profile and reloaded`);
      await onSaved?.();
      await load(true);
    } catch (err: any) {
      notify(err.message || `Failed to apply '${profileId}' profile`, true);
    } finally {
      if (mountedRef.current) setApplyingProfile(null);
    }
  };

  const checkUpdatesNow = async () => {
    setCheckingUpdatesNow(true);
    try {
      const res = await api<UpdateStatusResponse>("/api/v1/updates/check", {
        method: "POST",
        body: JSON.stringify({}),
      });
      if (mountedRef.current) setUpdateStatus(res);
      await onSaved?.();
      if (res.total_updates_available > 0) {
        notify(`Found ${res.total_updates_available} update(s) available`);
      } else {
        notify("Core and all installed packs are up to date");
      }
    } catch (err: any) {
      notify(err.message || "Update check failed", true);
    } finally {
      if (mountedRef.current) setCheckingUpdatesNow(false);
    }
  };

  const addTrustedKey = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newPubName.trim() || !newPubPem.trim()) {
      return notify("Publisher name and Ed25519 public key PEM are required", true);
    }
    setKeyMutating(true);
    try {
      const res = await api("/api/v1/security/trusted-keys", {
        method: "POST",
        body: JSON.stringify({
          publisher: newPubName.trim(),
          public_key_pem: newPubPem.trim(),
        }),
      });
      notify(`Pinned publisher key ${res.key_id} (${res.publisher})`);
      setNewPubName("");
      setNewPubPem("");
      await load();
      await onSaved?.();
    } catch (err: any) {
      notify(err.message || "Failed to pin publisher key", true);
    } finally {
      if (mountedRef.current) setKeyMutating(false);
    }
  };

  const trustOfficialKey = async () => {
    setTrustingOfficial(true);
    try {
      const res = await api("/api/v1/security/trust-official-key", { method: "POST" });
      notify(`Pinned official key ${res.key_id} (${res.publisher})`);
      await load();
      await onSaved?.();
    } catch (err: any) {
      notify(err.message || "Failed to pin official key", true);
    } finally {
      if (mountedRef.current) setTrustingOfficial(false);
    }
  };

  const triggerBrowserDownload = (blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const downloadBackup = async () => {
    setDownloadingBackup(true);
    try {
      const { blob, filename } = await apiBlob("/api/v1/backup/export", { method: "POST" });
      triggerBrowserDownload(blob, filename || "edbridge-backup.zip");
      notify("Downloaded WAL-safe backup archive (.env excluded)");
    } catch (err: any) {
      notify(err.message || "Failed to export backup", true);
    } finally {
      setDownloadingBackup(false);
    }
  };

  const downloadDiagnostics = async () => {
    setDownloadingDiag(true);
    try {
      const { blob, filename } = await apiBlob("/api/v1/diagnostics/bundle", { method: "GET" });
      triggerBrowserDownload(blob, filename || "edbridge-diagnostics.json");
      notify("Downloaded secret-scrubbed diagnostics bundle");
    } catch (err: any) {
      notify(err.message || "Failed to export diagnostics", true);
    } finally {
      setDownloadingDiag(false);
    }
  };

  const revokeKey = async (keyId: string) => {
    setKeyMutating(true);
    try {
      await api(`/api/v1/security/trusted-keys/${encodeURIComponent(keyId)}`, {
        method: "DELETE",
      });
      notify(`Revoked publisher key ${keyId}`);
      await load();
      await onSaved?.();
    } catch (err: any) {
      notify(err.message || "Failed to revoke key", true);
    } finally {
      if (mountedRef.current) setKeyMutating(false);
    }
  };

  if (loading) {
    return (
      <div className="card">
        <p className="muted">Loading security &amp; network settings...</p>
      </div>
    );
  }

  const mutating =
    saving || applyingProfile !== null || checkingUpdatesNow || trustingOfficial || keyMutating;

  return (
    <div>
      <SecurityProfilesCard
        activeProfile={activeProfile}
        profiles={profiles}
        applyingProfile={applyingProfile}
        busy={mutating}
        keepAuthMode={keepAuthMode}
        onChangeKeepAuthMode={setKeepAuthMode}
        onApplyProfile={(pid) => void applyProfile(pid)}
      />

      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="row-between" style={{ marginBottom: "0.6rem" }}>
          <div className="row" style={{ gap: "0.45rem" }}>
            <Shield size={16} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Outbound Network &amp; SSRF Protection</h2>
          </div>
          <span className={`badge ${effectivePrivate ? "b-warn" : "b-ok"}`}>
            {effectivePrivate
              ? `Private LAN Allowed (mode: ${authMode})`
              : `Private LAN Blocked (mode: ${authMode})`}
          </span>
        </div>
        <p className="muted" style={{ marginTop: 0, fontSize: "0.85rem" }}>
          Controls which outbound URLs plugins, webhooks, and the API Analyzer are allowed to contact.
          DNS results are resolved and checked on every redirect hop.
        </p>

        <div className="grid-2" style={{ gap: "0.85rem" }}>
          <div>
            <label className="field">
              <span>Private / LAN Network Policy</span>
              <select
                value={allowPrivate}
                onChange={(e) => setAllowPrivate(e.target.value as "auto" | "allow" | "block")}
              >
                <option value="auto">Auto (Allow in local mode, Block in remote mode)</option>
                <option value="allow">Always Allow (LAN / localhost webhooks)</option>
                <option value="block">Always Block (Strict remote SSRF protection)</option>
              </select>
            </label>
            <label className="check">
              <input
                type="checkbox"
                checked={blockLinkLocal}
                onChange={(e) => setBlockLinkLocal(e.target.checked)}
              />
              Block link-local &amp; cloud metadata IPs (<code>169.254.0.0/16</code>, <code>fe80::/10</code>)
            </label>
            <label className="check">
              <input
                type="checkbox"
                checked={requireHttps}
                onChange={(e) => setRequireHttps(e.target.checked)}
              />
              Require HTTPS for remote outbound requests
            </label>
            <label className="field" style={{ maxWidth: 180 }}>
              <span>Max Redirect Hops</span>
              <input
                type="number"
                min={0}
                max={20}
                value={maxRedirects}
                onChange={(e) => setMaxRedirects(Number(e.target.value))}
              />
            </label>
          </div>
          <div>
            <label className="field">
              <span>Explicitly Allowed Hosts / CIDRs (one per line)</span>
              <textarea
                rows={3}
                value={allowedHosts}
                onChange={(e) => setAllowedHosts(e.target.value)}
                placeholder={`${t("internal_host_example", "hooks.internal.local")}\n192.168.1.50/32`}
              />
            </label>
            <label className="field" style={{ marginBottom: 0 }}>
              <span>Explicitly Blocked Hosts / CIDRs (one per line)</span>
              <textarea
                rows={3}
                value={blockedHosts}
                onChange={(e) => setBlockedHosts(e.target.value)}
                placeholder={"*.untrusted.example\n10.255.0.0/16"}
              />
            </label>
          </div>
        </div>
      </div>

      <div className="grid-2" style={{ gap: "0.9rem", marginBottom: "0.9rem" }}>
        <div className="card">
          <h2>Reverse Proxy &amp; Plugin Trust</h2>
          <label className="field">
            <span>Trusted Reverse Proxies (IPs or CIDRs, one per line)</span>
            <textarea
              rows={3}
              value={trustedProxies}
              onChange={(e) => setTrustedProxies(e.target.value)}
              placeholder={"127.0.0.1\n::1\n10.0.0.0/8"}
            />
          </label>
          <p className="muted" style={{ fontSize: "0.78rem", marginTop: "-0.35rem" }}>
            <code>X-Forwarded-Proto</code> is honored only when the TCP peer matches this list.
          </p>
          <label className="check">
            <input
              type="checkbox"
              checked={requireTlsIngest}
              onChange={(e) => setRequireTlsIngest(e.target.checked)}
            />
            Require HTTPS for remote ingest clients (<code>{t("ingest_client", "Client")}</code> / webhooks)
          </label>
          <label className="field">
            <span>External Plugin Trust Mode</span>
            <select
              value={pluginTrustMode}
              onChange={(e) => setPluginTrustMode(e.target.value as "warn" | "strict")}
            >
              <option value="warn">warn — warn on unsigned plugins, block tampered</option>
              <option value="strict">strict — block unsigned AND tampered external plugins</option>
            </select>
          </label>
          <label className="check">
            <input
              type="checkbox"
              checked={requireSignedBus}
              onChange={(e) => setRequireSignedBus(e.target.checked)}
            />
            Require HMAC-SHA256 signed envelopes on the internal EventBus
          </label>
          <label className="field" style={{ marginBottom: 0 }}>
            <span>Bridge Pack Catalog URLs (one per line; empty disables default catalog)</span>
            <textarea
              id="pack-catalog-urls-input"
              rows={2}
              value={packCatalogUrls}
              onChange={(e) => setPackCatalogUrls(e.target.value)}
              placeholder="https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json"
            />
          </label>
        </div>

        <div className="card">
          <h2>Delivery Retry &amp; Dead-Letter Queue</h2>
          <p className="muted" style={{ marginTop: 0, fontSize: "0.85rem" }}>
            Failed outbound webhook/Discord deliveries are persisted in SQLite and automatically
            retried with exponential backoff before moving to the dead-letter queue.
          </p>
          <label className="check">
            <input
              type="checkbox"
              checked={retryEnabled}
              onChange={(e) => setRetryEnabled(e.target.checked)}
            />
            Enable automatic background retries for failed deliveries
          </label>
          <label className="field" style={{ maxWidth: 220 }}>
            <span>Max Total Attempts (before Dead-Letter)</span>
            <input
              type="number"
              min={1}
              max={20}
              value={retryMaxAttempts}
              onChange={(e) => setRetryMaxAttempts(Number(e.target.value))}
            />
          </label>
          <label className="field" style={{ marginBottom: 0 }}>
            <span>Backoff Delays in Seconds (comma-separated)</span>
            <input
              value={retryBackoff}
              onChange={(e) => setRetryBackoff(e.target.value)}
              placeholder="30, 120, 600"
            />
          </label>
        </div>
      </div>

      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="row-between" style={{ marginBottom: "0.5rem", gap: "0.5rem", flexWrap: "wrap" }}>
          <div className="row" style={{ gap: "0.45rem" }}>
            <Globe size={16} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Opt-In Background Update Checks</h2>
          </div>
          <div className="row" style={{ gap: "0.45rem" }}>
            {updateStatus && updateStatus.total_updates_available > 0 ? (
              <span id="security-updates-badge" className="badge b-warn">
                {updateStatus.total_updates_available} Update(s) Available
              </span>
            ) : (
              <span className={`badge ${updateCheckEnabled ? "b-ok" : ""}`}>
                {updateCheckEnabled ? "Background Checks On" : "Off (Opt-In)"}
              </span>
            )}
            <button
              id="security-check-updates-now-btn"
              className="sm"
              type="button"
              disabled={mutating}
              onClick={checkUpdatesNow}
            >
              <Globe size={12} /> {checkingUpdatesNow ? "Checking..." : "Check Now"}
            </button>
          </div>
        </div>
        <p className="muted" style={{ marginTop: 0, fontSize: "0.84rem" }}>
          Off by default — ED-Bridge never makes outbound update requests unless you opt in here
          or click <b>Check Now</b>. All checks obey your Outbound Network &amp; SSRF Policy above.
        </p>

        <div className="grid-2" style={{ gap: "0.85rem" }}>
          <div>
            <label className="check">
              <input
                id="update-check-enabled-toggle"
                type="checkbox"
                checked={updateCheckEnabled}
                onChange={(e) => setUpdateCheckEnabled(e.target.checked)}
              />
              Periodically check for newer Core releases &amp; signed Pack updates in the background
            </label>
            <label className="field" style={{ maxWidth: 220, marginBottom: 0 }}>
              <span>Check Interval (hours, 1–168)</span>
              <input
                id="update-check-interval-input"
                type="number"
                min={1}
                max={168}
                value={updateCheckIntervalHours}
                onChange={(e) => setUpdateCheckIntervalHours(Number(e.target.value))}
              />
            </label>
          </div>
          <div>
            <label className="field" style={{ marginBottom: 0 }}>
              <span>Core Release Metadata URL (leave blank to check Pack catalogs only)</span>
              <input
                id="core-release-url-input"
                value={coreReleaseCheckUrl}
                onChange={(e) => setCoreReleaseCheckUrl(e.target.value)}
                placeholder="https://api.github.com/repos/10-bones/EDBridge/releases/latest"
              />
            </label>
          </div>
        </div>

        {updateStatus && (
          <div
            style={{
              marginTop: "0.75rem",
              padding: "0.55rem 0.7rem",
              borderRadius: 6,
              border: "1px solid var(--border)",
              background: "var(--bg)",
              fontSize: "0.8rem",
              display: "flex",
              flexWrap: "wrap",
              justifyContent: "space-between",
              gap: "0.5rem",
              alignItems: "center",
            }}
          >
            <div>
              <span>
                Core: <code>v{updateStatus.core?.current_version || "?"}</code>
                {updateStatus.core_update_available && updateStatus.core?.latest_version ? (
                  <>
                    {" → "}
                    <b style={{ color: "var(--accent)" }}>v{updateStatus.core.latest_version}</b>
                  </>
                ) : updateStatus.core?.latest_version ? (
                  <span className="muted"> (up to date)</span>
                ) : null}
              </span>
              {" · "}
              <span>
                Pack updates: <b>{updateStatus.pack_updates_available}</b>
              </span>
              {updateStatus.last_checked_at && (
                <span className="muted">
                  {" · "}Last checked:{" "}
                  <code>{updateStatus.last_checked_at.replace("T", " ").slice(0, 19)} UTC</code>
                </span>
              )}
            </div>
            {updateStatus.core_update_available && updateStatus.core?.release_url && (
              <a
                className="btn sm primary"
                href={updateStatus.core.release_url}
                target="_blank"
                rel="noopener noreferrer"
                style={{ textDecoration: "none", display: "inline-flex", alignItems: "center", gap: 4 }}
              >
                <ExternalLink size={12} /> View Core Release
              </a>
            )}
          </div>
        )}
      </div>

      <SecurityIntegrationsCard
        metricsEnabled={metricsEnabled}
        metricsTokenConfigured={metricsTokenConfigured}
        metricsTokenInput={metricsTokenInput}
        clearMetricsToken={clearMetricsToken}
        auditLogPath={auditLogPath}
        proxyAuthEnabled={proxyAuthEnabled}
        proxyUserHeader={proxyUserHeader}
        proxyGroupsHeader={proxyGroupsHeader}
        proxyAdminGroups={proxyAdminGroups}
        proxyOperatorGroups={proxyOperatorGroups}
        proxyDefaultRole={proxyDefaultRole}
        hasTrustedProxies={parseLines(trustedProxies).length > 0}
        onChangeMetricsEnabled={setMetricsEnabled}
        onChangeMetricsTokenInput={setMetricsTokenInput}
        onChangeClearMetricsToken={setClearMetricsToken}
        onChangeAuditLogPath={setAuditLogPath}
        onChangeProxyAuthEnabled={setProxyAuthEnabled}
        onChangeProxyUserHeader={setProxyUserHeader}
        onChangeProxyGroupsHeader={setProxyGroupsHeader}
        onChangeProxyAdminGroups={setProxyAdminGroups}
        onChangeProxyOperatorGroups={setProxyOperatorGroups}
        onChangeProxyDefaultRole={setProxyDefaultRole}
      />

      <div className="row" style={{ marginBottom: "1rem" }}>
        <button className="primary" disabled={mutating} onClick={saveSecurity}>
          <Save size={14} /> {saving ? "Saving..." : "Save Security & Network Settings"}
        </button>
      </div>

      <div className="card">
        <div className="row-between" style={{ gap: "0.45rem", marginBottom: "0.45rem", flexWrap: "wrap" }}>
          <div className="row" style={{ gap: "0.45rem" }}>
            <KeyRound size={16} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Pinned Ed25519 Publisher Keys</h2>
          </div>
          {officialKey && (
            officialKey.trusted ? (
              <span className="badge b-ok">
                <ShieldCheck size={12} /> Official Key Pinned ({officialKey.key_id})
              </span>
            ) : (
              <button
                id="security-trust-official-key-btn"
                className="primary sm"
                disabled={mutating}
                onClick={trustOfficialKey}
              >
                <ShieldCheck size={13} />{" "}
                {trustingOfficial
                  ? "Trusting..."
                  : `Trust Official ED-Bridge Key (${officialKey.key_id})`}
              </button>
            )
          )}
        </div>
        <p className="muted" style={{ marginTop: 0, fontSize: "0.85rem" }}>
          Pin a plugin publisher&apos;s Ed25519 public key (SPKI PEM) so plugins shipped with{" "}
          <code>plugin.sig.json</code> verify automatically in <code>strict</code> mode without
          running <code>edbridge trust-plugin</code> on every update.
        </p>

        {publishers.length === 0 ? (
          <p className="muted">No publisher public keys pinned yet.</p>
        ) : (
          <table style={{ marginBottom: "1rem" }}>
            <thead>
              <tr>
                <th>Publisher</th>
                <th>Key Fingerprint</th>
                <th>Added (UTC)</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {publishers.map((p) => (
                <tr key={p.key_id}>
                  <td><strong>{p.publisher}</strong></td>
                  <td><code>{p.key_id}</code></td>
                  <td className="muted">{(p.added_at || "").replace("T", " ").slice(0, 19)}</td>
                  <td>
                    <button className="danger" disabled={mutating} onClick={() => revokeKey(p.key_id)}>
                      <Trash2 size={13} /> Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        <form onSubmit={addTrustedKey} style={{ borderTop: "1px solid var(--border)", paddingTop: "0.75rem" }}>
          <h3 style={{ marginTop: 0 }}>Pin New Publisher Public Key</h3>
          <label className="field" style={{ maxWidth: 360 }}>
            <span>Publisher Name</span>
            <input
              value={newPubName}
              onChange={(e) => setNewPubName(e.target.value)}
              placeholder={`e.g. ${t("publisher_example", "MyOrg Official")}`}
              required
            />
          </label>
          <label className="field">
            <span>Ed25519 Public Key (PEM)</span>
            <textarea
              rows={4}
              value={newPubPem}
              onChange={(e) => setNewPubPem(e.target.value)}
              placeholder={"-----BEGIN PUBLIC KEY-----\n...\n-----END PUBLIC KEY-----"}
              style={{ fontFamily: "monospace", fontSize: "0.82rem" }}
              required
            />
          </label>
          <button className="primary" type="submit" disabled={mutating}>
            <Plus size={14} /> Pin Publisher Key
          </button>
        </form>
      </div>

      <div className="card" style={{ marginTop: "0.9rem" }}>
        <div className="row" style={{ gap: "0.45rem", marginBottom: "0.45rem" }}>
          <FileArchive size={16} style={{ color: "var(--accent)" }} />
          <h2 style={{ margin: 0 }}>Backup &amp; Diagnostics</h2>
        </div>
        <p className="muted" style={{ marginTop: 0, fontSize: "0.85rem" }}>
          Export a WAL-safe snapshot of <code>edbridge.db</code> and <code>config.yaml</code>{" "}
          (with <code>.env</code> secrets excluded), or download a secret-scrubbed JSON diagnostics
          bundle for troubleshooting and bug reports.
        </p>
        <div className="row" style={{ gap: "0.6rem", flexWrap: "wrap", marginBottom: "0.65rem" }}>
          <button
            id="download-backup-btn"
            className="primary"
            disabled={downloadingBackup}
            onClick={downloadBackup}
          >
            <Download size={14} />{" "}
            {downloadingBackup ? "Exporting Backup..." : "Download Backup (.zip)"}
          </button>
          <button
            id="download-diagnostics-btn"
            disabled={downloadingDiag}
            onClick={downloadDiagnostics}
          >
            <FileJson size={14} />{" "}
            {downloadingDiag ? "Exporting Diagnostics..." : "Export Diagnostics (.json)"}
          </button>
        </div>
        <p className="muted" style={{ margin: 0, fontSize: "0.78rem" }}>
          CLI full restore &amp; optional <code>.env</code> inclusion:{" "}
          <code>edbridge backup --include-env</code> &middot;{" "}
          <code>edbridge restore backup.zip --force</code>
        </p>
      </div>
    </div>
  );
};
