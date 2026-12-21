import React, { useEffect, useState } from "react";
import {
  CheckCircle,
  MessageSquare,
  Plus,
  Radio,
  RefreshCw,
  Save,
  Shield,
  Terminal,
  Trash2,
} from "lucide-react";
import { api, DiscordAppConfig, DiscordAppStatusResponse } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

const MASK_SENTINEL = "••••••••";

function parseIdList(raw: string): string[] {
  return raw
    .split(/[,\n\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export const DiscordAppPanel: React.FC<Props> = ({ notify }) => {
  const [status, setStatus] = useState<DiscordAppStatusResponse | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [mode, setMode] = useState<"gateway" | "http">("gateway");
  const [commandName, setCommandName] = useState("edbridge");
  const [applicationId, setApplicationId] = useState("");
  const [publicKey, setPublicKey] = useState("");
  const [botToken, setBotToken] = useState("");
  const [saveTokenToEnv, setSaveTokenToEnv] = useState(true);
  const [guildIdsText, setGuildIdsText] = useState("");
  const [adminRoleIdsText, setAdminRoleIdsText] = useState("");
  const [registerOnStart, setRegisterOnStart] = useState(true);
  const [allowAllRoutesForRoles, setAllowAllRoutesForRoles] = useState(false);
  const [roleRoutes, setRoleRoutes] = useState<Record<string, string[]>>({});
  const [newRoleId, setNewRoleId] = useState("");
  const [customRouteInputs, setCustomRouteInputs] = useState<Record<string, string>>({});
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [registering, setRegistering] = useState(false);
  const [regResult, setRegResult] = useState<{ ok: boolean; detail: string } | null>(null);

  const hydrate = (data: DiscordAppStatusResponse) => {
    const c: DiscordAppConfig = data.config;
    setStatus(data);
    setEnabled(Boolean(c.enabled));
    setMode(c.mode === "http" ? "http" : "gateway");
    setCommandName(c.command_name || "edbridge");
    setApplicationId(c.application_id || "");
    setPublicKey(c.public_key || "");
    setBotToken(c.bot_token || (data.has_bot_token ? MASK_SENTINEL : ""));
    setGuildIdsText((c.guild_ids || []).join(", "));
    setAdminRoleIdsText((c.admin_role_ids || []).join(", "));
    setRegisterOnStart(c.register_commands_on_start !== false);
    setAllowAllRoutesForRoles(Boolean(c.allow_all_routes_for_roles));
    setRoleRoutes(c.role_routes ? { ...c.role_routes } : {});
    setDirty(false);
  };

  const load = async () => {
    try {
      const data = await api<DiscordAppStatusResponse>("/api/v1/interfaces/discord-app");
      hydrate(data);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const addRoleMapping = () => {
    const rid = newRoleId.trim();
    if (!rid) return notify("Enter a Discord Role ID", true);
    if (roleRoutes[rid]) return notify(`Role '${rid}' is already mapped`, true);
    setRoleRoutes((prev) => ({ ...prev, [rid]: [] }));
    setNewRoleId("");
    setDirty(true);
  };

  const removeRoleMapping = (rid: string) => {
    setRoleRoutes((prev) => {
      const next = { ...prev };
      delete next[rid];
      return next;
    });
    setDirty(true);
  };

  const toggleRoleRoute = (rid: string, routeId: string) => {
    setRoleRoutes((prev) => {
      const current = prev[rid] || [];
      if (routeId === "*") {
        return { ...prev, [rid]: current.includes("*") ? [] : ["*"] };
      }
      const withoutStar = current.filter((r) => r !== "*");
      const next = withoutStar.includes(routeId)
        ? withoutStar.filter((r) => r !== routeId)
        : [...withoutStar, routeId];
      return { ...prev, [rid]: next };
    });
    setDirty(true);
  };

  const addCustomRouteToRole = (rid: string) => {
    const routeId = (customRouteInputs[rid] || "").trim();
    if (!routeId) return;
    setRoleRoutes((prev) => {
      const current = (prev[rid] || []).filter((r) => r !== "*");
      if (current.includes(routeId)) return prev;
      return { ...prev, [rid]: [...current, routeId] };
    });
    setCustomRouteInputs((prev) => ({ ...prev, [rid]: "" }));
    setDirty(true);
  };

  const saveConfig = async () => {
    const cleanPub = publicKey.trim();
    if (cleanPub && !/^[0-9a-fA-F]{64}$/.test(cleanPub)) {
      return notify("Ed25519 Public Key must be a 64-character hex string", true);
    }
    if (enabled && mode === "http" && !cleanPub) {
      return notify("Ed25519 Public Key is required when enabled in HTTP Interactions mode", true);
    }
    setSaving(true);
    setRegResult(null);
    try {
      const payload: Record<string, any> = {
        enabled,
        mode,
        command_name: commandName.trim().toLowerCase() || "edbridge",
        application_id: applicationId.trim(),
        public_key: publicKey.trim(),
        guild_ids: parseIdList(guildIdsText),
        admin_role_ids: parseIdList(adminRoleIdsText),
        role_routes: roleRoutes,
        allow_all_routes_for_roles: allowAllRoutesForRoles,
        register_commands_on_start: registerOnStart,
      };
      const trimmedToken = botToken.trim();
      if (trimmedToken && trimmedToken !== MASK_SENTINEL) {
        if (saveTokenToEnv && !trimmedToken.startsWith("${")) {
          payload.bot_token = "${DISCORD_BOT_TOKEN}";
          payload.env_updates = { DISCORD_BOT_TOKEN: trimmedToken };
        } else {
          payload.bot_token = trimmedToken;
        }
      } else if (!trimmedToken) {
        payload.bot_token = "";
      }
      const res = await api<DiscordAppStatusResponse & { ok: boolean }>(
        "/api/v1/interfaces/discord-app",
        {
          method: "PUT",
          body: JSON.stringify(payload),
        },
      );
      hydrate(res);
      notify("Saved Discord Bot interface configuration");
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setSaving(false);
    }
  };

  const registerCommands = async () => {
    setRegistering(true);
    setRegResult(null);
    try {
      const res = await api<{
        ok: boolean;
        command_name: string;
        guild_ids: string[];
        scope: string;
      }>("/api/v1/interfaces/discord-app/register-commands", { method: "POST" });
      const scopeDesc =
        res.scope === "guild"
          ? `guild(s): ${res.guild_ids.join(", ")}`
          : "global application scope";
      setRegResult({
        ok: true,
        detail: `Registered /${res.command_name} slash commands (${scopeDesc}).`,
      });
      notify(`Registered /${res.command_name} slash commands`);
    } catch (err: any) {
      setRegResult({ ok: false, detail: err.message });
      notify(err.message, true);
    } finally {
      setRegistering(false);
    }
  };

  const routes = status?.routes || [];
  const subcommands = status?.slash_commands?.[0]?.options || [];
  const mappedRoles = Object.keys(roleRoutes);
  const isEnvToken = /^\$\{[A-Za-z_][A-Za-z0-9_]*(?::-)?\}$/.test(botToken.trim());

  return (
    <div>
      <div className="card">
        <div className="row-between" style={{ marginBottom: "0.75rem" }}>
          <div className="row" style={{ gap: "0.5rem" }}>
            <MessageSquare size={18} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Discord App &amp; Interactive Bot Interface</h2>
            <span className={`badge ${enabled ? "b-ok" : "b-info"}`}>
              {enabled ? `Enabled (${mode})` : "Disabled"}
            </span>
            {dirty && <span className="badge b-warn">Unsaved changes</span>}
          </div>
          <div className="row" style={{ gap: "0.45rem" }}>
            <button
              className="btn btn-sm"
              onClick={registerCommands}
              disabled={registering || dirty || !status?.has_bot_token || !applicationId.trim()}
              title={
                dirty
                  ? "Save & Reload your changes before registering slash commands"
                  : "Push slash command definitions to Discord immediately"
              }
            >
              <RefreshCw size={13} />
              {registering ? "Registering..." : "Register Slash Commands"}
            </button>
            <button className="btn btn-primary btn-sm" onClick={saveConfig} disabled={saving}>
              <Save size={13} />
              {saving ? "Saving..." : "Save & Reload"}
            </button>
          </div>
        </div>

        <p className="muted" style={{ fontSize: "0.82rem", marginTop: 0, marginBottom: "0.9rem" }}>
          Connect a Discord Application to handle slash commands (<code>/{commandName || "edbridge"}</code>)
          and interactive message buttons sent via <code>discord.app</code> destinations.
          Plain webhook destinations ignore action buttons automatically.
        </p>

        {regResult && (
          <div
            className="card"
            style={{
              marginBottom: "0.9rem",
              padding: "0.6rem 0.8rem",
              borderColor: regResult.ok ? "var(--ok)" : "var(--err)",
              background: "var(--bg-elevated)",
            }}
          >
            <div className="row" style={{ gap: "0.45rem", fontSize: "0.82rem" }}>
              <CheckCircle size={14} style={{ color: regResult.ok ? "var(--ok)" : "var(--err)" }} />
              <span>{regResult.detail}</span>
            </div>
          </div>
        )}

        <div className="grid-2" style={{ gap: "0.9rem" }}>
          <div>
            <label className="row" style={{ gap: "0.5rem", marginBottom: "0.75rem", cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={enabled}
                onChange={(e) => { setEnabled(e.target.checked); setDirty(true); }}
              />
              <span><strong>Enable Discord App Interface</strong></span>
            </label>

            <div className="field">
              <label>Connection Mode</label>
              <select value={mode} onChange={(e) => { setMode(e.target.value as "gateway" | "http"); setDirty(true); }}>
                <option value="gateway">Gateway WebSocket (Zero-Port Outbound — Recommended)</option>
                <option value="http">HTTP Interactions Endpoint (Ed25519 Signed Webhook)</option>
              </select>
              <span className="muted" style={{ fontSize: "0.74rem" }}>
                {mode === "gateway" ? (
                  <>
                    <Radio size={11} style={{ verticalAlign: "-1px" }} /> Connects outbound to
                    Discord Gateway — no public port or tunnel required. RBAC updates apply
                    immediately on save; toggling Gateway on/off takes effect on daemon restart.
                  </>
                ) : (
                  <>
                    Point Discord Developer Portal → Interactions Endpoint URL to{" "}
                    <code>POST {status?.interactions_path || "/discord/interactions"}</code>.
                    Ed25519 signature verification is enforced; updates apply immediately on save.
                  </>
                )}
              </span>
            </div>

            <div className="field">
              <label>Root Slash Command Name</label>
              <input
                value={commandName}
                onChange={(e) => { setCommandName(e.target.value); setDirty(true); }}
                placeholder="edbridge"
              />
              <span className="muted" style={{ fontSize: "0.73rem" }}>
                Lowercase letters, digits, <code>-</code>, or <code>_</code> (1–32 chars).
              </span>
            </div>

            <div className="field">
              <label>Guild IDs (optional, comma-separated)</label>
              <input
                value={guildIdsText}
                onChange={(e) => { setGuildIdsText(e.target.value); setDirty(true); }}
                placeholder="123456789012345678, 987654321098765432"
              />
              <span className="muted" style={{ fontSize: "0.73rem" }}>
                Guild-scoped slash commands appear instantly; leave blank for global registration.
              </span>
            </div>
          </div>

          <div>
            <div className="field">
              <label>Application ID</label>
              <input
                value={applicationId}
                onChange={(e) => { setApplicationId(e.target.value); setDirty(true); }}
                placeholder="Discord Application ID (snowflake)"
              />
            </div>

            <div className="field">
              <label>
                Bot Token{" "}
                {isEnvToken ? (
                  <span className="badge b-info" style={{ marginLeft: "0.35rem" }}>
                    Env var {botToken.trim()}
                  </span>
                ) : status?.has_bot_token ? (
                  <span className="badge b-ok" style={{ marginLeft: "0.35rem" }}>Configured</span>
                ) : null}
              </label>
              <input
                type={isEnvToken ? "text" : "password"}
                value={botToken}
                onChange={(e) => { setBotToken(e.target.value); setDirty(true); }}
                placeholder="${DISCORD_BOT_TOKEN} or paste token"
                autoComplete="off"
              />
              <label className="row" style={{ gap: "0.4rem", marginTop: "0.35rem", fontSize: "0.75rem", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={saveTokenToEnv}
                  onChange={(e) => setSaveTokenToEnv(e.target.checked)}
                />
                <span className="muted">
                  Store literal token in <code>.env</code> as <code>DISCORD_BOT_TOKEN</code> and reference <code>{"${DISCORD_BOT_TOKEN}"}</code>
                </span>
              </label>
            </div>

            <div className="field">
              <label>Ed25519 Public Key {mode === "http" ? "(Required for HTTP mode)" : "(Optional for Gateway)"}</label>
              <input
                value={publicKey}
                onChange={(e) => { setPublicKey(e.target.value); setDirty(true); }}
                placeholder="64-character hex public key from Discord Developer Portal"
              />
            </div>

            <div className="field">
              <label className="row" style={{ gap: "0.45rem", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={registerOnStart}
                  onChange={(e) => { setRegisterOnStart(e.target.checked); setDirty(true); }}
                />
                <span>Register slash commands automatically on daemon startup</span>
              </label>
            </div>
          </div>
        </div>
      </div>

      {/* Role-based Access Control */}
      <div className="card">
        <div className="row-between" style={{ marginBottom: "0.6rem" }}>
          <div className="row" style={{ gap: "0.45rem" }}>
            <Shield size={16} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Discord Role → Route Authorization (RBAC)</h2>
          </div>
          <label className="row" style={{ gap: "0.45rem", fontSize: "0.8rem", cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={allowAllRoutesForRoles}
              onChange={(e) => { setAllowAllRoutesForRoles(e.target.checked); setDirty(true); }}
            />
            <span>Allow any mapped Discord role to trigger all routes</span>
          </label>
        </div>

        <p className="muted" style={{ fontSize: "0.8rem", marginTop: 0, marginBottom: "0.85rem" }}>
          Authorization is fail-closed: Discord users without an Admin Role ID or an explicit Role → Route
          mapping receive an ephemeral denial when invoking <code>/{commandName || "edbridge"} trigger</code> or clicking action buttons.
          Timers remain restricted to Admin Role IDs.
        </p>

        <div className="field" style={{ maxWidth: "560px" }}>
          <label>Admin Discord Role IDs (comma-separated — full access to all routes &amp; timers)</label>
          <input
            value={adminRoleIdsText}
            onChange={(e) => { setAdminRoleIdsText(e.target.value); setDirty(true); }}
            placeholder="111222333444555666"
          />
        </div>

        <div className="row" style={{ gap: "0.5rem", marginBottom: "0.85rem", alignItems: "flex-end" }}>
          <div className="field" style={{ margin: 0, flex: "0 0 280px" }}>
            <label>Add Discord Role ID</label>
            <input
              value={newRoleId}
              onChange={(e) => setNewRoleId(e.target.value)}
              placeholder="Role ID snowflake (e.g. 998877665544332211)"
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addRoleMapping();
                }
              }}
            />
          </div>
          <button className="btn btn-sm" type="button" onClick={addRoleMapping}>
            <Plus size={13} /> Add Role Mapping
          </button>
        </div>

        {mappedRoles.length === 0 ? (
          <p className="muted" style={{ fontSize: "0.8rem" }}>
            No per-role route mappings configured yet. Only Admin Role IDs (above) can trigger routes from Discord.
          </p>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "0.65rem" }}>
            {mappedRoles.map((rid) => {
              const assigned = roleRoutes[rid] || [];
              const hasStar = assigned.includes("*");
              const knownAndCustom = Array.from(
                new Set([...routes, ...assigned.filter((r) => r !== "*")]),
              );
              return (
                <div
                  key={rid}
                  style={{
                    border: "1px solid var(--border)",
                    borderRadius: "8px",
                    padding: "0.65rem 0.8rem",
                    background: "var(--bg-elevated)",
                  }}
                >
                  <div className="row-between" style={{ marginBottom: "0.45rem" }}>
                    <div className="row" style={{ gap: "0.45rem" }}>
                      <span className="tag">Role {rid}</span>
                      <span className="muted" style={{ fontSize: "0.75rem" }}>
                        {hasStar
                          ? "Permitted: All routes (*)"
                          : `${assigned.length} route${assigned.length === 1 ? "" : "s"} permitted`}
                      </span>
                    </div>
                    <button
                      className="btn btn-sm btn-danger"
                      type="button"
                      onClick={() => removeRoleMapping(rid)}
                      title="Remove role mapping"
                    >
                      <Trash2 size={12} /> Remove
                    </button>
                  </div>
                  <div className="row" style={{ flexWrap: "wrap", gap: "0.45rem" }}>
                    <label
                      className="row"
                      style={{
                        gap: "0.3rem",
                        fontSize: "0.78rem",
                        padding: "0.2rem 0.5rem",
                        borderRadius: "6px",
                        border: "1px solid var(--border)",
                        cursor: "pointer",
                        background: hasStar ? "var(--accent-dim, rgba(240,136,62,0.16))" : "transparent",
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={hasStar}
                        onChange={() => toggleRoleRoute(rid, "*")}
                      />
                      <span><strong>* (All Routes)</strong></span>
                    </label>
                    {knownAndCustom.map((routeId) => {
                      const checked = hasStar || assigned.includes(routeId);
                      return (
                        <label
                          key={routeId}
                          className="row"
                          style={{
                            gap: "0.3rem",
                            fontSize: "0.78rem",
                            padding: "0.2rem 0.5rem",
                            borderRadius: "6px",
                            border: "1px solid var(--border)",
                            cursor: "pointer",
                            opacity: hasStar ? 0.6 : 1,
                          }}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={hasStar}
                            onChange={() => toggleRoleRoute(rid, routeId)}
                          />
                          <code>{routeId}</code>
                        </label>
                      );
                    })}
                    {knownAndCustom.length === 0 && !hasStar && (
                      <span className="muted" style={{ fontSize: "0.75rem" }}>
                        No routes configured yet — check <code>*</code> or add a route ID below.
                      </span>
                    )}
                  </div>
                  {!hasStar && (
                    <div className="row" style={{ gap: "0.35rem", marginTop: "0.45rem" }}>
                      <input
                        style={{ maxWidth: "220px", fontSize: "0.76rem", padding: "0.22rem 0.45rem" }}
                        value={customRouteInputs[rid] || ""}
                        onChange={(e) =>
                          setCustomRouteInputs((prev) => ({ ...prev, [rid]: e.target.value }))
                        }
                        placeholder="Add custom route_id..."
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            addCustomRouteToRole(rid);
                          }
                        }}
                      />
                      <button
                        className="btn btn-sm"
                        type="button"
                        onClick={() => addCustomRouteToRole(rid)}
                      >
                        <Plus size={11} /> Add Route
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Slash Command Preview */}
      <div className="card">
        <div className="row" style={{ gap: "0.45rem", marginBottom: "0.55rem" }}>
          <Terminal size={16} style={{ color: "var(--accent)" }} />
          <h2 style={{ margin: 0 }}>Slash Commands Preview</h2>
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))", gap: "0.55rem" }}>
          {subcommands.map((opt) => (
            <div
              key={opt.name}
              style={{
                border: "1px solid var(--border)",
                borderRadius: "8px",
                padding: "0.55rem 0.7rem",
                background: "var(--bg-elevated)",
              }}
            >
              <div style={{ fontWeight: 600, fontSize: "0.82rem", marginBottom: "0.2rem" }}>
                <code>/{commandName || "edbridge"} {opt.name}</code>
              </div>
              <div className="muted" style={{ fontSize: "0.75rem" }}>{opt.description}</div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};
