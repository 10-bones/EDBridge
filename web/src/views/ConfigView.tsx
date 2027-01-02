import React, { useEffect, useState } from "react";
import { Plus, Save, Trash2, CheckCircle, AlertTriangle, Send, Shield, ShieldCheck, ShieldAlert, ShieldOff, Lock } from "lucide-react";
import { api, CATEGORY_LABELS, type AuthUser } from "../api";
import { SchemaForm } from "../components/SchemaForm";
import { RawDataExplorer } from "../components/RawDataExplorer";
import { ExtensionsPanel } from "../components/ExtensionsPanel";
import { ApiAnalyzerPanel } from "../components/ApiAnalyzerPanel";
import { SecurityNetworkPanel } from "../components/SecurityNetworkPanel";
import { PacksPanel } from "../components/PacksPanel";
import { AiSettingsPanel } from "../components/AiSettingsPanel";
import { DiscordAppPanel } from "../components/DiscordAppPanel";
import { useVocabulary } from "../vocabulary";

export type ConfigTab =
  | "extensions"
  | "packs"
  | "ai"
  | "discord_app"
  | "plugins"
  | "targets"
  | "destinations"
  | "users"
  | "security"
  | "raw";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  authMode?: "local" | "remote";
  initialTab?: ConfigTab;
  onAuthChange?: () => void | Promise<void>;
}

export const ConfigView: React.FC<Props> = ({
  notify,
  user = null,
  authMode = "local",
  initialTab = "extensions",
  onAuthChange,
}) => {
  const { t } = useVocabulary();
  const [tab, setTab] = useState<ConfigTab>(initialTab);

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);
  const [config, setConfig] = useState<any>({});
  const [catalog, setCatalog] = useState<any>({});
  const [runtimeStatus, setRuntimeStatus] = useState<any>(null);
  const [users, setUsers] = useState<any[]>([]);
  const [sourcesOverview, setSourcesOverview] = useState<any>({ plugins: [], active_session: null });
  const [extensions, setExtensions] = useState<any[]>([]);
  const [showExtraSourceForm, setShowExtraSourceForm] = useState(false);

  // Editor state for targets/destinations
  const [newTargetId, setNewTargetId] = useState("");
  const [newTargetType, setNewTargetType] = useState("");
  const [newTargetSettings, setNewTargetSettings] = useState<Record<string, any>>({});

  const [newDestId, setNewDestId] = useState("");
  const [newDestType, setNewDestType] = useState("discord.webhook");
  const [newDestSettings, setNewDestSettings] = useState<Record<string, any>>({});

  // New destination bundle (group)
  const [newGrpId, setNewGrpId] = useState("");
  const [newGrpName, setNewGrpName] = useState("");
  const [newGrpCat, setNewGrpCat] = useState("personal_device");
  const [newGrpDests, setNewGrpDests] = useState<string[]>([]);

  // New user form & RBAC membership editor
  const [uName, setUName] = useState("");
  const [uPass, setUPass] = useState("");
  const [uRole, setURole] = useState("member");
  const [permUserId, setPermUserId] = useState<string>("");
  const [permCampaignId, setPermCampaignId] = useState<string>("");
  const [permFlags, setPermFlags] = useState<string[]>([]);
  const [permAllTargets, setPermAllTargets] = useState<boolean>(true);
  const [permTargets, setPermTargets] = useState<string[]>([]);
  const [permAllDests, setPermAllDests] = useState<boolean>(true);
  const [permDests, setPermDests] = useState<string[]>([]);

  const load = async () => {
    try {
      const [cfgRes, sc, st, us, ov, ex] = await Promise.all([
        api("/api/v1/config"),
        api("/api/v1/schemas"),
        api("/api/v1/status").catch(() => null),
        api("/api/v1/users").catch(() => ({ users: [] })),
        api("/api/v1/sources/overview").catch(() => ({ plugins: [], active_session: null })),
        api("/api/v1/extensions").catch(() => ({ extensions: [] })),
      ]);
      setConfig(cfgRes.config || {});
      setCatalog(sc);
      const tKeys = Object.keys(sc?.config_schemas?.targets || {});
      if (tKeys.length > 0) {
        setNewTargetType((prev) => (prev && tKeys.includes(prev) ? prev : tKeys[0]));
      }
      const dKeys = Object.keys(sc?.config_schemas?.destinations || {});
      if (dKeys.length > 0) {
        setNewDestType((prev) => (prev && dKeys.includes(prev) ? prev : dKeys[0]));
      }
      setRuntimeStatus(st);
      setUsers(us.users || []);
      setSourcesOverview(ov);
      setExtensions(ex.extensions || []);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const savePlugin = async (pid: string, enabled: boolean, settings: Record<string, any>) => {
    const existing = config.plugins?.[pid] || {};
    try {
      await api(`/api/v1/config/plugins/${encodeURIComponent(pid)}`, {
        method: "PUT",
        body: JSON.stringify({ ...existing, enabled, settings }),
      });
      notify(`Saved plugin '${pid}' and reloaded`);
      load();
      onAuthChange?.();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const saveTarget = async () => {
    const id = newTargetId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Target ID required", true);
    const existing = config.targets?.[id] || {};
    try {
      await api(`/api/v1/config/targets/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({
          ...existing,
          plugin: newTargetType,
          enabled: existing.enabled !== false,
          settings: newTargetSettings,
        }),
      });
      notify(`Saved target '${id}'`);
      setNewTargetId("");
      setNewTargetSettings({});
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const saveDest = async () => {
    const id = newDestId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Destination ID required", true);
    const existing = config.destinations?.[id] || {};
    try {
      await api(`/api/v1/config/destinations/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({
          ...existing,
          plugin: newDestType,
          enabled: existing.enabled !== false,
          settings: newDestSettings,
        }),
      });
      notify(`Saved destination '${id}'`);
      setNewDestId("");
      setNewDestSettings({});
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const testDest = async (id: string) => {
    try {
      const res = await api(`/api/v1/destinations/${encodeURIComponent(id)}/test`, { method: "POST" });
      if (res.success) notify(`Test sent to '${id}'!`);
      else notify(`Test failed for '${id}': ${res.error || "unknown error"}`, true);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const saveBundle = async () => {
    const id = newGrpId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Bundle ID required", true);
    try {
      await api(`/api/v1/config/destination_groups/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ name: newGrpName || id, description: "", category: newGrpCat, destinations: newGrpDests }),
      });
      notify(`Saved destination bundle '${id}'`);
      setNewGrpId("");
      setNewGrpName("");
      setNewGrpDests([]);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const openUserPerms = (u: any, cid: string) => {
    setPermUserId(u.user_id);
    setPermCampaignId(cid);
    const m = u.memberships?.[cid];
    if (m) {
      setPermFlags(m.permissions || []);
      setPermAllTargets(m.allowed_targets === null || m.allowed_targets === undefined);
      setPermTargets(m.allowed_targets || []);
      setPermAllDests(m.allowed_destinations === null || m.allowed_destinations === undefined);
      setPermDests(m.allowed_destinations || []);
    } else {
      setPermFlags(["campaign.view"]);
      setPermAllTargets(true);
      setPermTargets([]);
      setPermAllDests(true);
      setPermDests([]);
    }
  };

  const saveMembership = async () => {
    if (!permUserId || !permCampaignId) return notify("Select a user and campaign", true);
    try {
      await api(`/api/v1/users/${encodeURIComponent(permUserId)}/campaigns/${encodeURIComponent(permCampaignId)}`, {
        method: "PUT",
        body: JSON.stringify({
          permissions: permFlags,
          allowed_targets: permAllTargets ? null : permTargets,
          allowed_destinations: permAllDests ? null : permDests,
        }),
      });
      notify(`Saved permissions for campaign '${permCampaignId}'`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const revokeMembership = async (uid: string, cid: string) => {
    try {
      await api(`/api/v1/users/${encodeURIComponent(uid)}/campaigns/${encodeURIComponent(cid)}`, { method: "DELETE" });
      notify(`Revoked access to '${cid}'`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const switchAuthMode = async (next: "local" | "remote") => {
    try {
      await api("/api/v1/auth/mode", { method: "PATCH", body: JSON.stringify({ auth_mode: next }) });
      notify(`Switched auth mode to '${next}'`);
      onAuthChange?.();
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const delItem = async (section: string, id: string) => {
    try {
      await api(`/api/v1/config/${section}/${encodeURIComponent(id)}`, { method: "DELETE" });
      notify(`Deleted ${id}`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const addUser = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      await api("/api/v1/users", { method: "POST", body: JSON.stringify({ username: uName, password: uPass, role: uRole }) });
      notify(`Created user '${uName}'`);
      setUName("");
      setUPass("");
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const plugins: any[] = catalog.plugins || [];
  const targetSchemas = catalog.config_schemas?.targets || {};
  const destSchemas = catalog.config_schemas?.destinations || {};

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Configuration</h1>
          <p>Manage plugins, data sources (inputs), targets (outputs), and user accounts. Secrets stay masked.</p>
        </div>
      </div>

      <div className="tabs">
        <button className={`tab ${tab === "extensions" ? "active" : ""}`} onClick={() => setTab("extensions")}>Extensions</button>
        <button className={`tab ${tab === "packs" ? "active" : ""}`} onClick={() => setTab("packs")}>Packs &amp; Companions</button>
        <button className={`tab ${tab === "ai" ? "active" : ""}`} onClick={() => setTab("ai")}>AI Model</button>
        <button className={`tab ${tab === "discord_app" ? "active" : ""}`} onClick={() => setTab("discord_app")}>Discord Bot</button>
        <button className={`tab ${tab === "plugins" ? "active" : ""}`} onClick={() => setTab("plugins")}>Plugins</button>
        <button className={`tab ${tab === "targets" ? "active" : ""}`} onClick={() => setTab("targets")}>Data Sources</button>
        <button className={`tab ${tab === "destinations" ? "active" : ""}`} onClick={() => setTab("destinations")}>Targets</button>
        <button className={`tab ${tab === "users" ? "active" : ""}`} onClick={() => setTab("users")}>Users &amp; Roles</button>
        <button className={`tab ${tab === "security" ? "active" : ""}`} onClick={() => setTab("security")}>Security &amp; Network</button>
        <button className={`tab ${tab === "raw" ? "active" : ""}`} onClick={() => setTab("raw")}>Raw Config</button>
      </div>

      {tab === "extensions" && (
        <ExtensionsPanel extensions={extensions} notify={notify} onApplied={load} />
      )}

      {tab === "packs" && (
        <PacksPanel
          notify={notify}
          user={user}
          onOpenUpdateSettings={() => setTab("security")}
          onUpdatesChanged={onAuthChange}
          onPacksChanged={async () => {
            await onAuthChange?.();
            await load();
          }}
        />
      )}

      {tab === "ai" && <AiSettingsPanel notify={notify} onSaved={onAuthChange} />}

      {tab === "discord_app" && <DiscordAppPanel notify={notify} />}

      {tab === "plugins" && (
        <div>
          {(() => {
            const trustCounts = plugins.reduce(
              (acc: Record<string, number>, p: any) => {
                const st = p.trust?.status || "unknown";
                acc[st] = (acc[st] || 0) + 1;
                return acc;
              },
              {},
            );
            const trustMode = runtimeStatus?.plugin_trust_mode || config.app?.plugin_trust_mode || "warn";
            const signedBus = runtimeStatus?.require_signed_bus ?? config.app?.require_signed_bus ?? true;
            const busRejected = runtimeStatus?.bus_rejected ?? 0;
            const apiVer = runtimeStatus?.plugin_api_version || catalog.plugin_api_version || "1.0";
            return (
              <div className="card" style={{ marginBottom: "0.9rem" }}>
                <div className="row-between" style={{ marginBottom: "0.45rem" }}>
                  <div className="row" style={{ gap: "0.45rem" }}>
                    <Shield size={16} style={{ color: "var(--accent)" }} />
                    <h2 style={{ margin: 0 }}>Plugin Registry &amp; Signal Security</h2>
                    <span className="tag">Plugin API v{apiVer}</span>
                  </div>
                  <div className="row" style={{ gap: "0.4rem" }}>
                    <span
                      className={`badge ${trustMode === "strict" ? "b-ok" : "b-warn"}`}
                      title="Configured via app.plugin_trust_mode (strict blocks unsigned external plugins; warn logs a warning)"
                    >
                      Trust Mode: {trustMode}
                    </span>
                    <span
                      className={`badge ${signedBus ? "b-ok" : "b-warn"}`}
                      title="Per-session HKDF/HMAC-SHA256 signing on internal EventBus signals"
                    >
                      <Lock size={11} /> EventBus: {signedBus ? "Signed" : "Unsigned"}
                    </span>
                    {busRejected > 0 && (
                      <span className="badge b-err" title="Events dropped due to missing or invalid session signature">
                        <ShieldOff size={11} /> {busRejected} rejected
                      </span>
                    )}
                  </div>
                </div>
                <div className="row-between" style={{ gap: "0.5rem" }}>
                  <div className="row" style={{ gap: "0.4rem" }}>
                    {(trustCounts.builtin || 0) > 0 && (
                      <span className="badge b-info"><Shield size={11} /> {trustCounts.builtin} built-in</span>
                    )}
                    {(trustCounts.publisher_signed || 0) > 0 && (
                      <span className="badge b-ok"><ShieldCheck size={11} /> {trustCounts.publisher_signed} publisher-signed</span>
                    )}
                    {(trustCounts.signed || 0) > 0 && (
                      <span className="badge b-ok"><Lock size={11} /> {trustCounts.signed} locally signed</span>
                    )}
                    {(trustCounts.unsigned || 0) > 0 && (
                      <span className="badge b-warn"><ShieldAlert size={11} /> {trustCounts.unsigned} unsigned</span>
                    )}
                    {(trustCounts.remote_signed || 0) > 0 && (
                      <span className="badge b-ok"><Lock size={11} /> {trustCounts.remote_signed} remote signed</span>
                    )}
                    {(trustCounts.remote_unsigned || 0) > 0 && (
                      <span className="badge b-warn"><ShieldAlert size={11} /> {trustCounts.remote_unsigned} remote unsigned</span>
                    )}
                    {(trustCounts.subprocess || 0) > 0 && (
                      <span className="badge b-info"><Shield size={11} /> {trustCounts.subprocess} subprocess</span>
                    )}
                    {((trustCounts.remote_error || 0) + (trustCounts.subprocess_error || 0)) > 0 && (
                      <span className="badge b-err">
                        <ShieldOff size={11} /> {(trustCounts.remote_error || 0) + (trustCounts.subprocess_error || 0)} error
                      </span>
                    )}
                    {(trustCounts.tampered || 0) > 0 && (
                      <span className="badge b-err"><ShieldOff size={11} /> {trustCounts.tampered} tampered</span>
                    )}
                  </div>
                  <span className="muted" style={{ fontSize: "0.73rem" }}>
                    Trust third-party plugins via <code>edbridge trust-key</code> (Ed25519) or <code>edbridge trust-plugin</code>
                  </span>
                </div>
              </div>
            );
          })()}

          {plugins.map((p) => {
            const cfgKey = p.config_key || p.plugin_id;
            const pcfg = config.plugins?.[cfgKey] || { enabled: p.enabled !== false, settings: {} };
            const isEnabled = pcfg.enabled !== false;
            const align = p.alignment;
            const trust = p.trust || { status: "unknown", detail: "" };
            const trustTooltip = [
              trust.detail,
              trust.publisher ? `Publisher: ${trust.publisher}` : "",
              trust.key_id ? `Key ID: ${trust.key_id}` : "",
              trust.signed_by ? `Signed by: ${trust.signed_by}` : "",
              trust.signed_at ? `Signed at: ${trust.signed_at}` : "",
            ]
              .filter(Boolean)
              .join(" · ");
            const schema = catalog.config_schemas?.plugins?.[p.plugin_id];
            return (
              <div className="card" key={cfgKey}>
                <div className="row-between" style={{ marginBottom: "0.4rem" }}>
                  <div className="row">
                    <h2 style={{ margin: 0 }}>{p.name || p.plugin_id}</h2>
                    <span className="tag">v{p.version}</span>
                    {p.api_version && <span className="tag">API v{p.api_version}</span>}
                    {p.license && <span className="tag">{p.license}</span>}
                    {p.isolation === "subprocess" && (
                      <span className="tag" title="Isolated OS subprocess communicating over signed stdio JSON-RPC 2.0">
                        subprocess
                      </span>
                    )}
                    {p.isolation === "remote" && (
                      <span className="tag" title={p.endpoint || "Remote network JSON-RPC 2.0 plugin"}>
                        remote
                      </span>
                    )}
                    {trust.status === "builtin" && (
                      <span className="badge b-info" title={trustTooltip || "Built-in first-party plugin"}>
                        <Shield size={11} /> built-in
                      </span>
                    )}
                    {trust.status === "publisher_signed" && (
                      <span className="badge b-ok" title={trustTooltip || "Verified RFC 8032 Ed25519 publisher signature"}>
                        <ShieldCheck size={11} /> signed{trust.publisher ? ` · ${trust.publisher}` : ""}
                      </span>
                    )}
                    {trust.status === "signed" && (
                      <span className="badge b-ok" title={trustTooltip || "Verified local HMAC-SHA256 registry signature"}>
                        <Lock size={11} /> locally signed
                      </span>
                    )}
                    {trust.status === "remote_signed" && (
                      <span className="badge b-ok" title={trustTooltip || "Remote RPC signed with Standard Webhooks HMAC"}>
                        <Lock size={11} /> remote signed
                      </span>
                    )}
                    {trust.status === "remote_unsigned" && (
                      <span className="badge b-warn" title={trustTooltip || "Remote RPC without webhook_secret"}>
                        <ShieldAlert size={11} /> remote unsigned
                      </span>
                    )}
                    {trust.status === "remote_error" && (
                      <span className="badge b-err" title={trustTooltip || "Remote plugin unreachable or blocked"}>
                        <ShieldOff size={11} /> remote error
                      </span>
                    )}
                    {trust.status === "subprocess_error" && (
                      <span className="badge b-err" title={trustTooltip || "Isolated subprocess failed to start"}>
                        <ShieldOff size={11} /> subprocess error
                      </span>
                    )}
                    {trust.status === "unsigned" && (
                      <span className="badge b-warn" title={trustTooltip || "External plugin is not signed in the trusted registry"}>
                        <ShieldAlert size={11} /> unsigned
                      </span>
                    )}
                    {trust.status === "tampered" && (
                      <span className="badge b-err" title={trustTooltip || "Plugin digest mismatch — signature verification failed"}>
                        <ShieldOff size={11} /> tampered
                      </span>
                    )}
                    {!isEnabled ? (
                      <span className="badge b-disabled">disabled</span>
                    ) : align?.ok ? (
                      <span className="badge b-ok"><CheckCircle size={11} /> aligned</span>
                    ) : align ? (
                      <span className="badge b-err"><AlertTriangle size={11} /> alignment issue</span>
                    ) : null}
                  </div>
                  <label className="check" style={{ margin: 0 }}>
                    <input
                      type="checkbox"
                      checked={isEnabled}
                      onChange={(e) => savePlugin(cfgKey, e.target.checked, pcfg.settings || {})}
                    />
                    Enabled
                  </label>
                </div>
                <p className="muted" style={{ marginTop: 0 }}>{p.description}</p>
                {p.endpoint && (
                  <div className="muted" style={{ fontSize: "0.78rem", marginBottom: "0.5rem" }}>
                    Endpoint: <code>{p.endpoint}</code>
                  </div>
                )}
                {p.tags?.length > 0 && (
                  <div className="row" style={{ marginBottom: "0.6rem" }}>
                    {p.tags.map((t: string) => <span className="tag" key={t}>{t}</span>)}
                  </div>
                )}
                {align?.errors?.length > 0 && (
                  <div className="warn-box" style={{ color: "var(--err)", borderColor: "var(--err)", marginBottom: "0.45rem" }}>
                    {align.errors.join(" • ")}
                  </div>
                )}
                {align?.warnings?.length > 0 && (
                  <div className="warn-box" style={{ color: "var(--warn)", borderColor: "var(--warn)", marginBottom: "0.45rem" }}>
                    {align.warnings.join(" • ")}
                  </div>
                )}
                {schema && (
                  <div style={{ marginTop: "0.6rem" }}>
                    <SchemaForm
                      schema={schema}
                      value={pcfg.settings || {}}
                      onChange={(next) =>
                        setConfig((c: any) => ({
                          ...c,
                          plugins: { ...c.plugins, [cfgKey]: { ...pcfg, settings: next } },
                        }))
                      }
                    />
                    <button className="primary sm" onClick={() => savePlugin(cfgKey, isEnabled, config.plugins?.[cfgKey]?.settings || {})}>
                      <Save size={12} /> Save Settings
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {tab === "targets" && (
        <div>
          <div className="card">
            <div className="row-between" style={{ marginBottom: "0.5rem" }}>
              <div>
                <h2 style={{ margin: 0 }}>Automatic Plugin Data Sources</h2>
                <p className="muted" style={{ margin: "0.2rem 0 0", fontSize: "0.8rem" }}>
                  All data from every enabled, ready plugin is available automatically — no manual setup needed unless you want to watch extra specific resources or streams.
                </p>
              </div>
              {sourcesOverview.active_session && Object.keys(sourcesOverview.active_session).length > 0 && (
                <span className="badge b-ok">
                  Live Context:{" "}
                  {Object.entries(sourcesOverview.active_session)
                    .filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "")
                    .slice(0, 2)
                    .map(([k, v]) => `${k}: ${v}`)
                    .join(" • ")}
                </span>
              )}
            </div>
            <div className="grid-2" style={{ marginTop: "0.75rem", marginBottom: 0 }}>
              {(sourcesOverview.plugins || []).map((p: any) => {
                const badgeCls =
                  p.status === "active" || p.status === "ready"
                    ? "b-ok"
                    : p.status === "needs_config"
                      ? "b-warn"
                      : "b-err";
                return (
                  <div key={p.plugin_id} className="field-row" style={{ marginBottom: 0 }}>
                    <div className="row-between" style={{ marginBottom: "0.25rem" }}>
                      <b>{p.name}</b>
                      <span className={`badge ${badgeCls}`}>{p.status.replace("_", " ")}</span>
                    </div>
                    <div style={{ fontSize: "0.84rem", marginBottom: "0.2rem" }}>{p.summary}</div>
                    <div className="muted" style={{ fontSize: "0.76rem", marginBottom: "0.45rem" }}>{p.detail}</div>
                    <div className="row-between" style={{ gap: 6 }}>
                      <div className="row" style={{ gap: 4 }}>
                        {(p.auto_sources || []).map((s: any) => (
                          <span key={s.target_id} className="tag" title={`Auto source: ${s.plugin}`}>
                            auto: {s.label}
                          </span>
                        ))}
                        {(p.custom_sources || []).map((s: any) => (
                          <span key={s.target_id} className="tag" title={`Custom source: ${s.plugin}`}>
                            custom: {s.target_id}
                          </span>
                        ))}
                      </div>
                      {p.status === "needs_config" && (
                        <button type="button" className="sm" onClick={() => setTab("plugins")}>
                          Configure →
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          <ApiAnalyzerPanel notify={notify} onAdded={load} />

          <div className="card">
            <div className="row-between" style={{ marginBottom: "0.5rem" }}>
              <div>
                <h2 style={{ margin: 0 }}>Extra / Custom Watches</h2>
                <p className="muted" style={{ margin: "0.15rem 0 0", fontSize: "0.78rem" }}>
                  Optional: pin additional custom poll targets, REST APIs, or remote ingest streams.
                </p>
              </div>
              <button type="button" className="sm" onClick={() => setShowExtraSourceForm((s) => !s)}>
                <Plus size={12} /> {showExtraSourceForm ? "Hide Form" : "Add Extra Watch"}
              </button>
            </div>
            {Object.keys(config.targets || {}).length > 0 && (
              <table style={{ marginBottom: showExtraSourceForm ? "0.9rem" : 0 }}>
                <thead><tr><th>ID</th><th>Plugin</th><th>State</th><th></th></tr></thead>
                <tbody>
                  {Object.entries(config.targets || {}).map(([id, t]: [string, any]) => (
                    <tr key={id}>
                      <td><b>{id}</b></td>
                      <td><code>{t.plugin}</code></td>
                      <td><span className={`badge b-${t.enabled === false ? "disabled" : "enabled"}`}>{t.enabled === false ? "disabled" : "enabled"}</span></td>
                      <td>
                        <button className="sm danger" onClick={() => delItem("targets", id)}><Trash2 size={12} /></button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {showExtraSourceForm && (
              <div style={{ borderTop: Object.keys(config.targets || {}).length > 0 ? "1px solid var(--border)" : undefined, paddingTop: Object.keys(config.targets || {}).length > 0 ? "0.75rem" : 0 }}>
                <div className="row">
                  <label className="field" style={{ flex: 1 }}>
                    <span>Watch ID *</span>
                    <input value={newTargetId} onChange={(e) => setNewTargetId(e.target.value)} placeholder="e.g. primary_feed or status_api" />
                  </label>
                  <label className="field" style={{ flex: 1.3 }}>
                    <span>Source Type</span>
                    <select value={newTargetType} onChange={(e) => { setNewTargetType(e.target.value); setNewTargetSettings({}); }}>
                      {Object.keys(targetSchemas).map((k) => (
                        <option key={k} value={k}>{targetSchemas[k]?.title ? `${targetSchemas[k].title} (${k})` : k}</option>
                      ))}
                    </select>
                  </label>
                </div>
                {(catalog.studio_ui?.target_actions || [])
                  .filter((act: any) => act.target_type === newTargetType)
                  .map((act: any) => (
                    <div key={`${act.plugin_id}:${act.action}`} style={{ marginBottom: "0.55rem" }}>
                      <button
                        type="button"
                        className="sm"
                        onClick={async () => {
                          try {
                            const res = await api(
                              `/api/v1/plugins/${encodeURIComponent(act.plugin_id)}/actions/${encodeURIComponent(act.action)}`,
                              { method: "POST" },
                            );
                            const val = act.response_key ? res[act.response_key] : res.path;
                            if (val && act.apply_field) {
                              setNewTargetSettings((s) => ({ ...s, [act.apply_field]: val }));
                              notify(`Detected: ${val}`);
                            } else if (val) {
                              notify(`Result: ${val}`);
                            } else {
                              notify(act.not_found_message || "No value detected automatically", true);
                            }
                          } catch (err: any) {
                            notify(err.message, true);
                          }
                        }}
                      >
                        {act.label}
                      </button>
                    </div>
                  ))}
                <SchemaForm schema={targetSchemas[newTargetType]} value={newTargetSettings} onChange={setNewTargetSettings} />
                <button className="primary" onClick={async () => { await saveTarget(); setShowExtraSourceForm(false); }}>
                  <Save size={14} /> Save Extra Watch
                </button>
              </div>
            )}
          </div>
        </div>
      )}

      {tab === "destinations" && (
        <div>
          <div className="grid-2">
            <div className="card">
              <h2>Targets (Outputs)</h2>
              <p className="muted" style={{ marginTop: 0, fontSize: "0.78rem" }}>
                Where finished cards and notifications are sent (Discord webhooks for alpha; SMS, ntfy, Email, and webhooks ready for expansion).
              </p>
              <table>
                <thead><tr><th>ID</th><th>Category</th><th>Plugin</th><th></th></tr></thead>
                <tbody>
                  {Object.entries(config.destinations || {}).map(([id, d]: [string, any]) => {
                    const cat = d.category || destSchemas[d.plugin]?.["x-category"] || "messaging";
                    return (
                      <tr key={id}>
                        <td><b>{id}</b></td>
                        <td><span className="tag">{CATEGORY_LABELS[cat] || cat}</span></td>
                        <td><code style={{ fontSize: "0.76rem" }}>{d.plugin}</code></td>
                        <td>
                          <div className="row" style={{ gap: 4, justifyContent: "flex-end" }}>
                            <button className="sm" title="Send test notification" onClick={() => testDest(id)}><Send size={11} /> Test</button>
                            <button className="sm danger" onClick={() => delItem("destinations", id)}><Trash2 size={12} /></button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="card">
              <h2><Plus size={14} /> Add / Update Target</h2>
              <label className="field">
                <span>Target ID *</span>
                <input value={newDestId} onChange={(e) => setNewDestId(e.target.value)} placeholder="e.g. ops_announcements" />
              </label>
              <label className="field">
                <span>Target Type</span>
                <select value={newDestType} onChange={(e) => { setNewDestType(e.target.value); setNewDestSettings({}); }}>
                  {Object.entries(
                    Object.keys(destSchemas).reduce((acc: Record<string, string[]>, k) => {
                      const cat = destSchemas[k]?.["x-category"] || "messaging";
                      (acc[cat] = acc[cat] || []).push(k);
                      return acc;
                    }, {}),
                  ).map(([cat, keys]) => (
                    <optgroup key={cat} label={CATEGORY_LABELS[cat] || cat}>
                      {keys.map((k) => <option key={k} value={k}>{destSchemas[k]?.title || k}</option>)}
                    </optgroup>
                  ))}
                </select>
              </label>
              <SchemaForm schema={destSchemas[newDestType]} value={newDestSettings} onChange={setNewDestSettings} />
              <button className="primary" onClick={saveDest}><Save size={14} /> Save Target</button>
            </div>
          </div>

          <div className="grid-2">
            <div className="card">
              <h2>Target Bundles (Groups)</h2>
              {Object.keys(config.destination_groups || {}).length === 0 ? (
                <p className="muted">No bundles yet. Group output targets (e.g. Discord + SMS) to post to them together in a route.</p>
              ) : (
                <table>
                  <thead><tr><th>Bundle</th><th>Category</th><th>Members</th><th></th></tr></thead>
                  <tbody>
                    {Object.entries(config.destination_groups || {}).map(([gid, g]: [string, any]) => (
                      <tr key={gid}>
                        <td><b>{g.name || gid}</b> <span className="muted" style={{ fontSize: "0.72rem" }}>({gid})</span></td>
                        <td><span className="tag">{CATEGORY_LABELS[g.category] || g.category}</span></td>
                        <td><code style={{ fontSize: "0.75rem" }}>{(g.destinations || []).join(", ") || "—"}</code></td>
                        <td><button className="sm danger" onClick={() => delItem("destination_groups", gid)}><Trash2 size={12} /></button></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
            <div className="card">
              <h2><Plus size={14} /> Add / Update Bundle</h2>
              <div className="row">
                <label className="field" style={{ flex: 1 }}>
                  <span>Bundle ID *</span>
                  <input value={newGrpId} onChange={(e) => setNewGrpId(e.target.value)} placeholder="e.g. personal_alerts" />
                </label>
                <label className="field" style={{ flex: 1 }}>
                  <span>Display Name</span>
                  <input value={newGrpName} onChange={(e) => setNewGrpName(e.target.value)} placeholder="Personal Alerts" />
                </label>
              </div>
              <label className="field">
                <span>Category</span>
                <select value={newGrpCat} onChange={(e) => setNewGrpCat(e.target.value)}>
                  {Object.entries(CATEGORY_LABELS).map(([k, lbl]) => <option key={k} value={k}>{lbl}</option>)}
                </select>
              </label>
              <div style={{ marginBottom: "0.65rem" }}>
                <div className="muted" style={{ fontSize: "0.76rem", marginBottom: 4 }}>Include Targets</div>
                {Object.keys(config.destinations || {}).map((did) => (
                  <label className="check" key={did}>
                    <input
                      type="checkbox"
                      checked={newGrpDests.includes(did)}
                      onChange={() => setNewGrpDests((prev) => (prev.includes(did) ? prev.filter((x) => x !== did) : [...prev, did]))}
                    />
                    {did}
                  </label>
                ))}
              </div>
              <button className="primary" onClick={saveBundle}><Save size={14} /> Save Bundle</button>
            </div>
          </div>
        </div>
      )}

      {tab === "users" && (
        <div>
          <div className="card row-between" style={{ marginBottom: "1rem" }}>
            <div>
              <b>Login Enforcement Mode:</b>{" "}
              <span className={`badge ${authMode === "remote" ? "b-ok" : "b-warn"}`}>{authMode}</span>
              <span className="muted" style={{ marginLeft: 8, fontSize: "0.8rem" }}>
                {authMode === "local"
                  ? "Local auto-admin is active. Create an admin account and switch to remote to enforce logins and per-campaign permissions."
                  : "Users must sign in; per-campaign, card, source, and destination permissions are enforced."}
              </span>
            </div>
            <button
              className="sm"
              onClick={() => switchAuthMode(authMode === "local" ? "remote" : "local")}
            >
              Switch to {authMode === "local" ? "remote" : "local"}
            </button>
          </div>

          <div className="grid-2">
            <div className="card">
              <h2>Accounts</h2>
              {users.length === 0 ? <p className="muted">No user accounts yet.</p> : (
                <table>
                  <thead><tr><th>Username</th><th>Role</th><th>Campaigns</th><th></th></tr></thead>
                  <tbody>
                    {users.map((u) => {
                      const memKeys = Object.keys(u.memberships || {});
                      const firstCid = Object.keys(config.campaigns || {})[0] || "";
                      return (
                        <tr key={u.user_id}>
                          <td>
                            <b>{u.username}</b>
                            {u.disabled && <span className="badge b-err" style={{ marginLeft: 4 }}>disabled</span>}
                          </td>
                          <td><span className="tag">{u.role}</span></td>
                          <td className="muted" style={{ fontSize: "0.75rem" }}>
                            {u.role === "admin" ? "All (admin)" : memKeys.length ? memKeys.join(", ") : "None"}
                          </td>
                          <td>
                            <div className="row" style={{ gap: 4, justifyContent: "flex-end" }}>
                              {u.role !== "admin" && (
                                <button className="sm" title="Edit campaign permissions" onClick={() => openUserPerms(u, firstCid)}>
                                  <Shield size={11} /> Access
                                </button>
                              )}
                              <button
                                className="sm danger"
                                onClick={async () => {
                                  if (!window.confirm(`Delete user '${u.username}'? This cannot be undone.`)) return;
                                  try {
                                    await api(`/api/v1/users/${encodeURIComponent(u.user_id)}`, { method: "DELETE" });
                                    notify(`Deleted user '${u.username}'`);
                                    load();
                                  } catch (err: any) {
                                    notify(err.message, true);
                                  }
                                }}
                              >
                                <Trash2 size={12} />
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
            <form className="card" onSubmit={addUser}>
              <h2><Plus size={14} /> Add User</h2>
              <label className="field"><span>Username *</span><input required value={uName} onChange={(e) => setUName(e.target.value)} /></label>
              <label className="field"><span>Password * (min 6)</span><input type="password" required minLength={6} value={uPass} onChange={(e) => setUPass(e.target.value)} /></label>
              <label className="field">
                <span>Role</span>
                <select value={uRole} onChange={(e) => setURole(e.target.value)}>
                  <option value="member">{t("member", "Member").toLowerCase()} ({t("group", "Workspace").toLowerCase()}-scoped)</option>
                  <option value="operator">operator ({t("group", "Workspace").toLowerCase()}-scoped)</option>
                  <option value="admin">admin (full access)</option>
                </select>
              </label>
              <button className="primary" type="submit">Create User</button>
            </form>
          </div>

          {permUserId && (
            <div className="card">
              <h2>
                <span><Shield size={14} style={{ verticalAlign: "middle" }} /> Campaign Access &amp; Granular Permissions</span>
                <button className="sm" onClick={() => setPermUserId("")}>Close</button>
              </h2>
              {(() => {
                const targetUser = users.find((u) => u.user_id === permUserId);
                const campIds = Object.keys(config.campaigns || {});
                const allPerms: string[] = catalog.all_permissions || [];
                const presets: Record<string, string[]> = catalog.permission_presets || {};
                if (!targetUser) return null;
                if (campIds.length === 0) {
                  return <p className="muted">Create a campaign first in the Campaigns tab before assigning per-campaign permissions.</p>;
                }
                return (
                  <div>
                    <div className="row" style={{ marginBottom: "0.75rem" }}>
                      <label className="field" style={{ flex: 1, marginBottom: 0 }}>
                        <span>User</span>
                        <input disabled value={`${targetUser.username} (${targetUser.role})`} />
                      </label>
                      <label className="field" style={{ flex: 1, marginBottom: 0 }}>
                        <span>Campaign</span>
                        <select value={permCampaignId} onChange={(e) => openUserPerms(targetUser, e.target.value)}>
                          {campIds.map((cid) => <option key={cid} value={cid}>{config.campaigns[cid]?.name || cid}</option>)}
                        </select>
                      </label>
                      <label className="field" style={{ flex: 1, marginBottom: 0 }}>
                        <span>Apply Preset</span>
                        <select value="" onChange={(e) => e.target.value && presets[e.target.value] && setPermFlags([...presets[e.target.value]])}>
                          <option value="">Pick preset...</option>
                          {Object.keys(presets).map((p) => <option key={p} value={p}>{p}</option>)}
                        </select>
                      </label>
                    </div>

                    <h3>Permissions</h3>
                    <div className="row" style={{ gap: "0.75rem", marginBottom: "0.85rem" }}>
                      {allPerms.map((p) => (
                        <label className="check" key={p} style={{ margin: 0 }}>
                          <input
                            type="checkbox"
                            checked={permFlags.includes(p)}
                            onChange={() => setPermFlags((prev) => (prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]))}
                          />
                          <code>{p}</code>
                        </label>
                      ))}
                    </div>

                    <div className="grid-2">
                      <div>
                        <h3>Allowed Data Sources</h3>
                        <label className="check">
                          <input type="checkbox" checked={permAllTargets} onChange={(e) => setPermAllTargets(e.target.checked)} />
                          All sources in campaign
                        </label>
                        {!permAllTargets && Object.keys(config.targets || {}).map((tid) => (
                          <label className="check" key={tid}>
                            <input
                              type="checkbox"
                              checked={permTargets.includes(tid)}
                              onChange={() => setPermTargets((prev) => (prev.includes(tid) ? prev.filter((x) => x !== tid) : [...prev, tid]))}
                            />
                            {tid}
                          </label>
                        ))}
                      </div>
                      <div>
                        <h3>Allowed Targets &amp; Bundles (Outputs)</h3>
                        <label className="check">
                          <input type="checkbox" checked={permAllDests} onChange={(e) => setPermAllDests(e.target.checked)} />
                          All targets &amp; bundles in campaign
                        </label>
                        {!permAllDests && [
                          ...Object.keys(config.destinations || {}).map((d) => ({ id: d, kind: "dest" })),
                          ...Object.keys(config.destination_groups || {}).map((g) => ({ id: g, kind: "bundle" })),
                        ].map((item) => (
                          <label className="check" key={item.id}>
                            <input
                              type="checkbox"
                              checked={permDests.includes(item.id)}
                              onChange={() => setPermDests((prev) => (prev.includes(item.id) ? prev.filter((x) => x !== item.id) : [...prev, item.id]))}
                            />
                            {item.id} <span className="tag">{item.kind}</span>
                          </label>
                        ))}
                      </div>
                    </div>

                    <div className="row" style={{ marginTop: "0.75rem" }}>
                      <button className="primary" onClick={saveMembership}><Save size={14} /> Save Access</button>
                      {targetUser.memberships?.[permCampaignId] && (
                        <button className="danger" onClick={() => revokeMembership(permUserId, permCampaignId)}>Revoke Campaign Access</button>
                      )}
                    </div>
                  </div>
                );
              })()}
            </div>
          )}
        </div>
      )}

      {tab === "security" && (
        <SecurityNetworkPanel
          notify={notify}
          onSaved={async () => {
            await Promise.all([load(), onAuthChange?.()]);
          }}
        />
      )}

      {tab === "raw" && (
        <div className="card">
          <h2>Raw Configuration (Secrets Masked)</h2>
          <p className="muted" style={{ marginTop: 0 }}>Read-only view of the active <code>config.yaml</code>. Secret values remain masked.</p>
          <RawDataExplorer data={config} />
        </div>
      )}
    </div>
  );
};
