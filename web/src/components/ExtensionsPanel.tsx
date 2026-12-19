import React, { useState } from "react";
import { CheckCircle, ChevronDown, ChevronRight, Package, Server, Sparkles } from "lucide-react";
import { api } from "../api";

interface Props {
  extensions: any[];
  notify: (msg: string, isErr?: boolean) => void;
  onApplied: () => void;
}

const KIND_LABELS: Record<string, string> = {
  game_suite: "Game Suite",
  server_bundle: "Server Pack",
  workflow_pack: "Workflow Pack",
};

export const ExtensionsPanel: React.FC<Props> = ({ extensions, notify, onApplied }) => {
  const [openId, setOpenId] = useState<string>(extensions[0]?.extension_id || "");
  const [pluginToggles, setPluginToggles] = useState<Record<string, Record<string, boolean>>>({});
  const [inputVals, setInputVals] = useState<Record<string, Record<string, string>>>({});
  const [flagVals, setFlagVals] = useState<Record<string, Record<string, boolean>>>({});
  const [includeTemplates, setIncludeTemplates] = useState<Record<string, boolean>>({});
  const [includeCampaigns, setIncludeCampaigns] = useState<Record<string, boolean>>({});
  const [applying, setApplying] = useState<string>("");

  const getPluginChecked = (ext: any, spec: any): boolean => {
    const map = pluginToggles[ext.extension_id];
    if (map && spec.plugin_id in map) return map[spec.plugin_id];
    const st = ext.status?.plugins?.[spec.plugin_id];
    if (st && st.configured) return Boolean(st.enabled);
    return Boolean(spec.enabled_by_default);
  };

  const setPluginChecked = (extId: string, pid: string, val: boolean) => {
    setPluginToggles((prev) => ({
      ...prev,
      [extId]: { ...(prev[extId] || {}), [pid]: val },
    }));
  };

  const getFlag = (ext: any, flg: any): boolean => {
    const map = flagVals[ext.extension_id];
    if (map && flg.key in map) return map[flg.key];
    return Boolean(flg.default);
  };

  const setFlag = (extId: string, key: string, val: boolean) => {
    setFlagVals((prev) => ({
      ...prev,
      [extId]: { ...(prev[extId] || {}), [key]: val },
    }));
  };

  const getInput = (ext: any, fld: any): string => {
    const map = inputVals[ext.extension_id];
    if (map && fld.key in map) return map[fld.key];
    return fld.default || "";
  };

  const setInput = (extId: string, key: string, val: string) => {
    setInputVals((prev) => ({
      ...prev,
      [extId]: { ...(prev[extId] || {}), [key]: val },
    }));
  };

  const applyExtension = async (ext: any) => {
    const eid = ext.extension_id;
    setApplying(eid);
    try {
      const pluginsPayload: Record<string, boolean> = {};
      for (const spec of [...(ext.default_plugins || []), ...(ext.optional_plugins || [])]) {
        pluginsPayload[spec.plugin_id] = getPluginChecked(ext, spec);
      }
      const flagsPayload: Record<string, boolean> = {};
      for (const flg of ext.flags || []) {
        flagsPayload[flg.key] = getFlag(ext, flg);
      }
      const inputsPayload: Record<string, string> = {};
      for (const fld of ext.inputs || []) {
        const v = getInput(ext, fld).trim();
        if (v) inputsPayload[fld.key] = v;
      }
      const res = await api(`/api/v1/extensions/${encodeURIComponent(eid)}/apply`, {
        method: "POST",
        body: JSON.stringify({
          plugins: pluginsPayload,
          flags: flagsPayload,
          inputs: inputsPayload,
          include_templates: includeTemplates[eid] ?? true,
          include_campaigns: includeCampaigns[eid] ?? true,
        }),
      });
      const s = res.summary || {};
      const parts: string[] = [];
      if (s.enabled_plugins?.length) parts.push(`${s.enabled_plugins.length} plugin(s) enabled`);
      if (s.added_targets?.length) parts.push(`+${s.added_targets.length} source(s)`);
      if (s.added_destinations?.length) parts.push(`+${s.added_destinations.length} target(s)`);
      if (s.added_groups?.length) parts.push(`+${s.added_groups.length} group(s)`);
      if (s.added_templates?.length) parts.push(`+${s.added_templates.length} card(s)`);
      notify(`Applied ${ext.name}: ${parts.join(", ") || "updated preferences"}`);
      onApplied();
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setApplying("");
    }
  };

  if (!extensions.length) {
    return (
      <div className="card">
        <p className="muted">No extension packs registered.</p>
      </div>
    );
  }

  return (
    <div>
      <div className="card">
        <div className="row-between">
          <div>
            <h2 style={{ margin: 0 }}>Pre-Packaged Extensions &amp; Server Packs</h2>
            <p className="muted" style={{ margin: "0.2rem 0 0", fontSize: "0.82rem" }}>
              Extensions pre-configure standard game suites and destination server bundles while keeping the core engine 100% modular. Every component is optional — toggle only what you use.
            </p>
          </div>
        </div>
      </div>

      {extensions.map((ext) => {
        const isOpen = openId === ext.extension_id;
        const st = ext.status || {};
        const Icon = ext.kind === "server_bundle" ? Server : Package;
        const hasTemplates = Object.keys(ext.templates || {}).length > 0;
        const hasCampaigns = Object.keys(ext.campaigns || {}).length > 0;

        return (
          <div className="card" key={ext.extension_id}>
            <div
              className="row-between"
              style={{ cursor: "pointer" }}
              onClick={() => setOpenId(isOpen ? "" : ext.extension_id)}
            >
              <div className="row" style={{ gap: 8 }}>
                {isOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                <Icon size={17} color="var(--accent)" />
                <h2 style={{ margin: 0 }}>{ext.name}</h2>
                <span className="tag">{KIND_LABELS[ext.kind] || ext.kind}</span>
                <span className="tag">v{ext.version}</span>
                {st.installed ? (
                  <span className="badge b-ok"><CheckCircle size={11} /> active</span>
                ) : (
                  <span className="badge">available</span>
                )}
              </div>
              <button
                type="button"
                className="sm"
                onClick={(e) => {
                  e.stopPropagation();
                  setOpenId(isOpen ? "" : ext.extension_id);
                }}
              >
                {isOpen ? "Hide Preferences" : "Configure"}
              </button>
            </div>
            <p className="muted" style={{ margin: "0.4rem 0 0.5rem", fontSize: "0.84rem" }}>
              {ext.description}
            </p>
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              {(ext.tags || []).map((t: string) => (
                <span className="tag" key={t}>{t}</span>
              ))}
              {st.active_targets?.length > 0 && (
                <span className="badge b-ok">{st.active_targets.length} source(s)</span>
              )}
              {st.active_destinations?.length > 0 && (
                <span className="badge b-ok">{st.active_destinations.length} target(s)</span>
              )}
              {st.active_groups?.length > 0 && (
                <span className="badge b-ok">{st.active_groups.length} group(s)</span>
              )}
            </div>

            {isOpen && (
              <div style={{ marginTop: "0.9rem", paddingTop: "0.85rem", borderTop: "1px solid var(--border)" }}>
                {(ext.default_plugins || []).length > 0 && (
                  <div style={{ marginBottom: "0.8rem" }}>
                    <h3 style={{ margin: "0 0 0.4rem", fontSize: "0.84rem", textTransform: "uppercase", color: "var(--muted)" }}>
                      Included by Default (Optional)
                    </h3>
                    <div className="grid-2" style={{ marginBottom: 0 }}>
                      {ext.default_plugins.map((spec: any) => (
                        <label key={spec.plugin_id} className="field-row" style={{ cursor: "pointer", display: "block", marginBottom: 0 }}>
                          <div className="row" style={{ gap: 8 }}>
                            <input
                              type="checkbox"
                              checked={getPluginChecked(ext, spec)}
                              onChange={(e) => setPluginChecked(ext.extension_id, spec.plugin_id, e.target.checked)}
                            />
                            <b>{spec.label || spec.plugin_id}</b>
                            <span className="tag">{spec.plugin_id}</span>
                          </div>
                          {spec.description && (
                            <div className="muted" style={{ fontSize: "0.76rem", marginTop: 4 }}>{spec.description}</div>
                          )}
                        </label>
                      ))}
                    </div>
                  </div>
                )}

                {(ext.optional_plugins || []).length > 0 && (
                  <div style={{ marginBottom: "0.8rem" }}>
                    <h3 style={{ margin: "0 0 0.4rem", fontSize: "0.84rem", textTransform: "uppercase", color: "var(--muted)" }}>
                      Optional Integrations
                    </h3>
                    <div className="grid-2" style={{ marginBottom: 0 }}>
                      {ext.optional_plugins.map((spec: any) => (
                        <label key={spec.plugin_id} className="field-row" style={{ cursor: "pointer", display: "block", marginBottom: 0 }}>
                          <div className="row" style={{ gap: 8 }}>
                            <input
                              type="checkbox"
                              checked={getPluginChecked(ext, spec)}
                              onChange={(e) => setPluginChecked(ext.extension_id, spec.plugin_id, e.target.checked)}
                            />
                            <b>{spec.label || spec.plugin_id}</b>
                            <span className="tag">{spec.plugin_id}</span>
                          </div>
                          {spec.description && (
                            <div className="muted" style={{ fontSize: "0.76rem", marginTop: 4 }}>{spec.description}</div>
                          )}
                        </label>
                      ))}
                    </div>
                  </div>
                )}

                {(ext.flags || []).length > 0 && (
                  <div style={{ marginBottom: "0.8rem" }}>
                    {ext.flags.map((flg: any) => (
                      <label key={flg.key} className="check" style={{ alignItems: "flex-start" }}>
                        <input
                          type="checkbox"
                          checked={getFlag(ext, flg)}
                          onChange={(e) => setFlag(ext.extension_id, flg.key, e.target.checked)}
                        />
                        <div>
                          <div><b>{flg.label}</b></div>
                          {flg.description && <div className="muted" style={{ fontSize: "0.76rem" }}>{flg.description}</div>}
                        </div>
                      </label>
                    ))}
                  </div>
                )}

                {(ext.inputs || []).length > 0 && (
                  <div style={{ marginBottom: "0.85rem" }}>
                    <h3 style={{ margin: "0 0 0.45rem", fontSize: "0.84rem", textTransform: "uppercase", color: "var(--muted)" }}>
                      Extension Credentials &amp; Options (Leave Blank to Skip)
                    </h3>
                    <div className="grid-2" style={{ marginBottom: 0 }}>
                      {ext.inputs.map((fld: any) => (
                        <div className="field" key={fld.key} style={{ marginBottom: "0.45rem" }}>
                          <label>
                            {fld.label}
                            {fld.for_plugin && <span className="tag" style={{ marginLeft: 6 }}>{fld.for_plugin}</span>}
                          </label>
                          <input
                            type={fld.secret ? "password" : "text"}
                            value={getInput(ext, fld)}
                            onChange={(e) => setInput(ext.extension_id, fld.key, e.target.value)}
                            placeholder={fld.placeholder || ""}
                          />
                          {fld.help_text && <div className="muted" style={{ fontSize: "0.72rem", marginTop: 2 }}>{fld.help_text}</div>}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                <div className="row-between" style={{ flexWrap: "wrap", gap: 8 }}>
                  <div className="row" style={{ gap: 14 }}>
                    {hasTemplates && (
                      <label className="check" style={{ margin: 0 }}>
                        <input
                          type="checkbox"
                          checked={includeTemplates[ext.extension_id] ?? true}
                          onChange={(e) =>
                            setIncludeTemplates((p) => ({ ...p, [ext.extension_id]: e.target.checked }))
                          }
                        />
                        Install starter card templates ({Object.keys(ext.templates).length})
                      </label>
                    )}
                    {hasCampaigns && (
                      <label className="check" style={{ margin: 0 }}>
                        <input
                          type="checkbox"
                          checked={includeCampaigns[ext.extension_id] ?? true}
                          onChange={(e) =>
                            setIncludeCampaigns((p) => ({ ...p, [ext.extension_id]: e.target.checked }))
                          }
                        />
                        Create starter campaign
                      </label>
                    )}
                  </div>
                  <button
                    type="button"
                    className="primary"
                    disabled={applying === ext.extension_id}
                    onClick={() => applyExtension(ext)}
                  >
                    <Sparkles size={14} /> {applying === ext.extension_id ? "Applying..." : "Apply Extension Preferences"}
                  </button>
                </div>
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
};
