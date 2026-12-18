import React, { useEffect, useState } from "react";
import { Plus, Save, Trash2, CheckCircle, AlertTriangle } from "lucide-react";
import { api } from "../api";
import { SchemaForm } from "../components/SchemaForm";
import { RawDataExplorer } from "../components/RawDataExplorer";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

export const ConfigView: React.FC<Props> = ({ notify }) => {
  const [tab, setTab] = useState<"plugins" | "targets" | "destinations" | "users" | "raw">("plugins");
  const [config, setConfig] = useState<any>({});
  const [catalog, setCatalog] = useState<any>({});
  const [users, setUsers] = useState<any[]>([]);

  // Editor state for targets/destinations
  const [newTargetId, setNewTargetId] = useState("");
  const [newTargetType, setNewTargetType] = useState("elite_dangerous.edmc");
  const [newTargetSettings, setNewTargetSettings] = useState<Record<string, any>>({});

  const [newDestId, setNewDestId] = useState("");
  const [newDestType, setNewDestType] = useState("discord.webhook");
  const [newDestSettings, setNewDestSettings] = useState<Record<string, any>>({});

  // New user form
  const [uName, setUName] = useState("");
  const [uPass, setUPass] = useState("");
  const [uRole, setURole] = useState("commander");

  const load = async () => {
    try {
      const [cfgRes, sc, us] = await Promise.all([
        api("/api/v1/config"),
        api("/api/v1/schemas"),
        api("/api/v1/users").catch(() => ({ users: [] })),
      ]);
      setConfig(cfgRes.config || {});
      setCatalog(sc);
      setUsers(us.users || []);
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
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const saveTarget = async () => {
    const id = newTargetId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Target ID required", true);
    try {
      await api(`/api/v1/config/targets/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ plugin: newTargetType, enabled: true, settings: newTargetSettings }),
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
    try {
      await api(`/api/v1/config/destinations/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ plugin: newDestType, enabled: true, settings: newDestSettings }),
      });
      notify(`Saved destination '${id}'`);
      setNewDestId("");
      setNewDestSettings({});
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
          <p>Manage plugins, permissions, registered targets, destinations, and users. Secrets stay masked.</p>
        </div>
      </div>

      <div className="tabs">
        <button className={`tab ${tab === "plugins" ? "active" : ""}`} onClick={() => setTab("plugins")}>Plugins</button>
        <button className={`tab ${tab === "targets" ? "active" : ""}`} onClick={() => setTab("targets")}>Targets</button>
        <button className={`tab ${tab === "destinations" ? "active" : ""}`} onClick={() => setTab("destinations")}>Destinations</button>
        <button className={`tab ${tab === "users" ? "active" : ""}`} onClick={() => setTab("users")}>Users & Roles</button>
        <button className={`tab ${tab === "raw" ? "active" : ""}`} onClick={() => setTab("raw")}>Raw Config</button>
      </div>

      {tab === "plugins" && (
        <div>
          {plugins.map((p) => {
            const pcfg = config.plugins?.[p.plugin_id] || { enabled: true, settings: {} };
            const align = p.alignment;
            const schema = catalog.config_schemas?.plugins?.[p.plugin_id];
            return (
              <div className="card" key={p.plugin_id}>
                <div className="row-between" style={{ marginBottom: "0.4rem" }}>
                  <div className="row">
                    <h2 style={{ margin: 0 }}>{p.name || p.plugin_id}</h2>
                    <span className="tag">v{p.version}</span>
                    {p.license && <span className="tag">{p.license}</span>}
                    {align?.ok ? (
                      <span className="badge b-ok"><CheckCircle size={11} /> aligned</span>
                    ) : (
                      <span className="badge b-err"><AlertTriangle size={11} /> alignment issue</span>
                    )}
                  </div>
                  <label className="check" style={{ margin: 0 }}>
                    <input
                      type="checkbox"
                      checked={pcfg.enabled !== false}
                      onChange={(e) => savePlugin(p.plugin_id, e.target.checked, pcfg.settings || {})}
                    />
                    Enabled
                  </label>
                </div>
                <p className="muted" style={{ marginTop: 0 }}>{p.description}</p>
                {p.tags?.length > 0 && (
                  <div className="row" style={{ marginBottom: "0.6rem" }}>
                    {p.tags.map((t: string) => <span className="tag" key={t}>{t}</span>)}
                  </div>
                )}
                {align?.errors?.length > 0 && (
                  <div className="warn-box" style={{ color: "var(--err)", borderColor: "var(--err)" }}>
                    {align.errors.join(" • ")}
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
                          plugins: { ...c.plugins, [p.plugin_id]: { ...pcfg, settings: next } },
                        }))
                      }
                    />
                    <button className="primary sm" onClick={() => savePlugin(p.plugin_id, pcfg.enabled !== false, config.plugins?.[p.plugin_id]?.settings || {})}>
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
        <div className="grid-2">
          <div className="card">
            <h2>Registered Targets</h2>
            <table>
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
          </div>
          <div className="card">
            <h2><Plus size={14} /> Add / Update Target</h2>
            <label className="field">
              <span>Target ID *</span>
              <input value={newTargetId} onChange={(e) => setNewTargetId(e.target.value)} placeholder="e.g. my_edmc" />
            </label>
            <label className="field">
              <span>Target Type</span>
              <select value={newTargetType} onChange={(e) => { setNewTargetType(e.target.value); setNewTargetSettings({}); }}>
                {Object.keys(targetSchemas).map((k) => <option key={k} value={k}>{k}</option>)}
              </select>
            </label>
            <SchemaForm schema={targetSchemas[newTargetType]} value={newTargetSettings} onChange={setNewTargetSettings} />
            <button className="primary" onClick={saveTarget}><Save size={14} /> Save Target</button>
          </div>
        </div>
      )}

      {tab === "destinations" && (
        <div className="grid-2">
          <div className="card">
            <h2>Destination Servers</h2>
            <table>
              <thead><tr><th>ID</th><th>Plugin</th><th>State</th><th></th></tr></thead>
              <tbody>
                {Object.entries(config.destinations || {}).map(([id, d]: [string, any]) => (
                  <tr key={id}>
                    <td><b>{id}</b></td>
                    <td><code>{d.plugin}</code></td>
                    <td><span className={`badge b-${d.enabled === false ? "disabled" : "enabled"}`}>{d.enabled === false ? "disabled" : "enabled"}</span></td>
                    <td>
                      <button className="sm danger" onClick={() => delItem("destinations", id)}><Trash2 size={12} /></button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="card">
            <h2><Plus size={14} /> Add / Update Destination</h2>
            <label className="field">
              <span>Destination ID *</span>
              <input value={newDestId} onChange={(e) => setNewDestId(e.target.value)} placeholder="e.g. squadron_discord" />
            </label>
            <label className="field">
              <span>Destination Type</span>
              <select value={newDestType} onChange={(e) => { setNewDestType(e.target.value); setNewDestSettings({}); }}>
                {Object.keys(destSchemas).map((k) => <option key={k} value={k}>{k}</option>)}
              </select>
            </label>
            <SchemaForm schema={destSchemas[newDestType]} value={newDestSettings} onChange={setNewDestSettings} />
            <button className="primary" onClick={saveDest}><Save size={14} /> Save Destination</button>
          </div>
        </div>
      )}

      {tab === "users" && (
        <div className="grid-2">
          <div className="card">
            <h2>Accounts</h2>
            {users.length === 0 ? <p className="muted">No user accounts (Local Solo mode).</p> : (
              <table>
                <thead><tr><th>Username</th><th>Role</th><th></th></tr></thead>
                <tbody>
                  {users.map((u) => (
                    <tr key={u.user_id}>
                      <td>{u.username}</td>
                      <td><span className="tag">{u.role}</span></td>
                      <td>
                        <button className="sm danger" onClick={async () => { await api(`/api/v1/users/${u.user_id}`, { method: "DELETE" }); load(); }}>
                          <Trash2 size={12} />
                        </button>
                      </td>
                    </tr>
                  ))}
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
                <option value="commander">commander</option>
                <option value="operator">operator</option>
                <option value="admin">admin</option>
              </select>
            </label>
            <button className="primary" type="submit">Create User</button>
          </form>
        </div>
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
