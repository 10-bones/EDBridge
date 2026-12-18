import React, { useEffect, useState } from "react";
import { Pause, Play, Plus, Save, Send, Trash2, Edit3, Eye } from "lucide-react";
import { api, AuthUser, Campaign, hasPerm } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user: AuthUser | null;
  onSelectCampaign?: (campaignId: string) => void;
  onChanged?: () => void;
}

const EMPTY_CAMPAIGN: Omit<Campaign, "campaign_id"> = {
  name: "",
  description: "",
  domain: "gaming",
  color: "#f0883e",
  enabled: true,
  tags: [],
  targets: [],
  enrichers: [],
  destinations: [],
  destination_groups: [],
  templates: [],
  routes: [],
  variables: {},
};

export const CampaignsView: React.FC<Props> = ({ notify, user, onSelectCampaign, onChanged }) => {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [resources, setResources] = useState<any>({ targets: [], destinations: [], destination_groups: {} });
  const [catalog, setCatalog] = useState<any>({ enrichers: [], templates: {}, formatters: [] });
  const [routes, setRoutes] = useState<any[]>([]);
  const [editingId, setEditingId] = useState<string>("");
  const [draft, setDraft] = useState<Omit<Campaign, "campaign_id">>({ ...EMPTY_CAMPAIGN });
  const [varsText, setVarsText] = useState<string>("{}");
  const [showForm, setShowForm] = useState<boolean>(false);

  const load = async () => {
    try {
      const [cRes, rRes, sc, rt] = await Promise.all([
        api("/api/v1/campaigns"),
        api("/api/v1/resources"),
        api("/api/v1/schemas"),
        api("/api/v1/routes"),
      ]);
      setCampaigns(cRes.campaigns || []);
      setResources(rRes);
      setCatalog(sc);
      setRoutes(rt.routes || []);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const toggle = (arr: string[], item: string) =>
    arr.includes(item) ? arr.filter((x) => x !== item) : [...arr, item];

  const startNew = () => {
    setEditingId(`campaign_${Date.now().toString().slice(-4)}`);
    setDraft({ ...EMPTY_CAMPAIGN });
    setVarsText("{}");
    setShowForm(true);
  };

  const startEdit = (c: Campaign) => {
    setEditingId(c.campaign_id);
    const { campaign_id: _, ...rest } = c;
    setDraft({ ...EMPTY_CAMPAIGN, ...rest });
    setVarsText(JSON.stringify(c.variables || {}, null, 2));
    setShowForm(true);
  };

  const save = async () => {
    const id = editingId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Campaign ID is required", true);
    let variables: Record<string, any> = {};
    try {
      variables = varsText.trim() ? JSON.parse(varsText) : {};
    } catch (err: any) {
      return notify(`Invalid variables JSON: ${err.message}`, true);
    }
    try {
      await api(`/api/v1/campaigns/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ ...draft, variables }),
      });
      notify(`Saved campaign '${draft.name || id}'`);
      setShowForm(false);
      await load();
      onChanged?.();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const remove = async (id: string) => {
    try {
      await api(`/api/v1/campaigns/${encodeURIComponent(id)}`, { method: "DELETE" });
      notify(`Deleted campaign '${id}'`);
      await load();
      onChanged?.();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const action = async (id: string, kind: "pause" | "resume" | "trigger" | "dry") => {
    try {
      if (kind === "pause" || kind === "resume") {
        const res = await api(`/api/v1/campaigns/${encodeURIComponent(id)}/${kind}`, { method: "POST" });
        const count = (res.paused_routes || res.resumed_routes || []).length;
        notify(`${kind === "pause" ? "Paused" : "Resumed"} ${count} route(s) in '${id}'`);
      } else {
        const res = await api(`/api/v1/campaigns/${encodeURIComponent(id)}/trigger`, {
          method: "POST",
          body: JSON.stringify({ force: true, dry_run: kind === "dry" }),
        });
        notify(`${kind === "dry" ? "Dry-ran" : "Triggered"} ${(res.results || []).length} route(s) in '${id}'`);
      }
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const isAdmin = user?.role === "admin";
  const targets: any[] = resources.targets || [];
  const dests: any[] = resources.destinations || [];
  const groups: Record<string, any> = resources.destination_groups || {};
  const enrichers: string[] = catalog.enrichers || [];
  const templateIds = Object.keys(catalog.templates || {});
  const routeIds = routes.map((r) => r.route_id);

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Campaigns</h1>
          <p>Group disparate data sources (inputs), custom cards, schedules, and output target bundles to run simultaneously.</p>
        </div>
        {isAdmin && (
          <button className="primary" onClick={startNew}><Plus size={14} /> New Campaign</button>
        )}
      </div>

      {showForm && (
        <div className="card" style={{ borderLeft: `4px solid ${draft.color || "#f0883e"}` }}>
          <h2>
            <span>{campaigns.some((c) => c.campaign_id === editingId) ? `Edit Campaign: ${editingId}` : "New Campaign"}</span>
            <button type="button" className="sm" onClick={() => setShowForm(false)}>Cancel</button>
          </h2>
          <div className="row">
            <label className="field" style={{ flex: 1 }}>
              <span>Campaign ID *</span>
              <input
                type="text"
                value={editingId}
                disabled={!isAdmin && campaigns.some((c) => c.campaign_id === editingId)}
                onChange={(e) => setEditingId(e.target.value)}
                placeholder="e.g. ed_colonisation"
              />
            </label>
            <label className="field" style={{ flex: 1.3 }}>
              <span>Display Name</span>
              <input type="text" value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} placeholder="ED Colonisation Ops" />
            </label>
            <label className="field" style={{ width: 130 }}>
              <span>Domain</span>
              <select value={draft.domain} onChange={(e) => setDraft({ ...draft, domain: e.target.value })}>
                <option value="gaming">Gaming</option>
                <option value="community">Community</option>
                <option value="personal">Personal</option>
                <option value="ops">Ops / Project</option>
                <option value="general">General</option>
              </select>
            </label>
            <label className="field" style={{ width: 64 }}>
              <span>Color</span>
              <input type="color" className="color-swatch" value={draft.color || "#f0883e"} onChange={(e) => setDraft({ ...draft, color: e.target.value })} />
            </label>
          </div>
          <label className="field">
            <span>Description</span>
            <input type="text" value={draft.description} onChange={(e) => setDraft({ ...draft, description: e.target.value })} placeholder="What this campaign tracks and publishes..." />
          </label>
          <label className="check">
            <input type="checkbox" checked={draft.enabled} onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })} />
            Campaign Enabled (uncheck to pause all automatic triggers in this campaign)
          </label>

          <div className="grid-2" style={{ marginTop: "0.75rem" }}>
            <div>
              <h3>Data Sources ({draft.targets.length})</h3>
              {targets.length === 0 ? <p className="muted">No targets configured.</p> : targets.map((t) => (
                <label className="check" key={t.target_id}>
                  <input type="checkbox" checked={draft.targets.includes(t.target_id)} onChange={() => setDraft({ ...draft, targets: toggle(draft.targets, t.target_id) })} />
                  {t.target_id} <span className="tag">{t.plugin}</span>
                </label>
              ))}
              <h3 style={{ marginTop: "0.75rem" }}>Default Enrichers ({draft.enrichers.length})</h3>
              <div className="row">
                {enrichers.map((en) => (
                  <label className="check" key={en}>
                    <input type="checkbox" checked={draft.enrichers.includes(en)} onChange={() => setDraft({ ...draft, enrichers: toggle(draft.enrichers, en) })} />
                    <code>{en}</code>
                  </label>
                ))}
              </div>
              <h3 style={{ marginTop: "0.75rem" }}>Cards / Templates ({draft.templates.length})</h3>
              {templateIds.length === 0 ? <p className="muted">No saved templates yet.</p> : templateIds.map((tid) => (
                <label className="check" key={tid}>
                  <input type="checkbox" checked={draft.templates.includes(tid)} onChange={() => setDraft({ ...draft, templates: toggle(draft.templates, tid) })} />
                  {catalog.templates[tid]?.name || tid} <span className="tag">{tid}</span>
                </label>
              ))}
            </div>
            <div>
              <h3>Targets / Outputs ({draft.destinations.length})</h3>
              {dests.length === 0 ? <p className="muted">No output targets configured.</p> : dests.map((d) => (
                <label className="check" key={d.destination_id}>
                  <input type="checkbox" checked={draft.destinations.includes(d.destination_id)} onChange={() => setDraft({ ...draft, destinations: toggle(draft.destinations, d.destination_id) })} />
                  {d.destination_id} <span className="tag">{d.category}</span>
                </label>
              ))}
              {Object.keys(groups).length > 0 && (
                <>
                  <h3 style={{ marginTop: "0.75rem" }}>Target Bundles ({draft.destination_groups.length})</h3>
                  {Object.entries(groups).map(([gid, g]: [string, any]) => (
                    <label className="check" key={gid}>
                      <input type="checkbox" checked={draft.destination_groups.includes(gid)} onChange={() => setDraft({ ...draft, destination_groups: toggle(draft.destination_groups, gid) })} />
                      {g.name || gid} <span className="tag">{(g.destinations || []).length} dests</span>
                    </label>
                  ))}
                </>
              )}
              <h3 style={{ marginTop: "0.75rem" }}>Routes / Schedules ({draft.routes.length})</h3>
              {routeIds.length === 0 ? <p className="muted">No routes configured yet.</p> : routeIds.map((rid) => (
                <label className="check" key={rid}>
                  <input type="checkbox" checked={draft.routes.includes(rid)} onChange={() => setDraft({ ...draft, routes: toggle(draft.routes, rid) })} />
                  {rid}
                </label>
              ))}
            </div>
          </div>

          <label className="field" style={{ marginTop: "0.75rem" }}>
            <span>Campaign Variables JSON (accessible as <code>{"{{campaign.<key>}}"}</code> in cards)</span>
            <textarea style={{ minHeight: 68, fontFamily: "ui-monospace, Consolas, monospace" }} value={varsText} onChange={(e) => setVarsText(e.target.value)} />
          </label>
          <button className="primary" onClick={save}><Save size={14} /> Save Campaign</button>
        </div>
      )}

      {campaigns.length === 0 ? (
        <div className="card">
          <p className="muted" style={{ margin: 0 }}>
            {isAdmin
              ? "No campaigns yet. Click New Campaign to bundle sources, custom cards, schedules, and destinations together."
              : "No campaigns are assigned to your account yet. Ask an admin to grant campaign access."}
          </p>
        </div>
      ) : (
        <div className="grid-2">
          {campaigns.map((c) => {
            const canManage = hasPerm(user, "campaign.manage", c.campaign_id);
            const canSend = hasPerm(user, "card.send", c.campaign_id);
            return (
              <div className="card" key={c.campaign_id} style={{ borderLeft: `4px solid ${c.color || "#f0883e"}` }}>
                <div className="row-between" style={{ marginBottom: "0.35rem" }}>
                  <div className="row">
                    <h2 style={{ margin: 0 }}>{c.name || c.campaign_id}</h2>
                    <span className="tag">{c.domain}</span>
                    <span className={`badge ${c.enabled ? "b-ok" : "b-warn"}`}>{c.enabled ? "active" : "disabled"}</span>
                  </div>
                  <div className="row" style={{ gap: 4 }}>
                    {canManage && (
                      <button type="button" className="sm" title="Edit campaign" onClick={() => startEdit(c)}><Edit3 size={12} /></button>
                    )}
                    {isAdmin && (
                      <button type="button" className="sm danger" title="Delete campaign" onClick={() => remove(c.campaign_id)}><Trash2 size={12} /></button>
                    )}
                  </div>
                </div>
                {c.description && <p className="muted" style={{ marginTop: 0, fontSize: "0.84rem" }}>{c.description}</p>}
                <div className="row" style={{ gap: "0.4rem", marginBottom: "0.75rem" }}>
                  <span className="tag">{c.targets.length} source(s)</span>
                  <span className="tag">{c.templates.length} card(s)</span>
                  <span className="tag">{c.routes.length} route(s)</span>
                  <span className="tag">{c.destinations.length} target(s)</span>
                  {c.destination_groups.length > 0 && <span className="tag">{c.destination_groups.length} bundle(s)</span>}
                </div>
                <div className="row" style={{ gap: "0.4rem" }}>
                  {onSelectCampaign && (
                    <button type="button" className="sm" onClick={() => onSelectCampaign(c.campaign_id)}>
                      <Eye size={12} /> Focus
                    </button>
                  )}
                  {canSend && (
                    <button type="button" className="sm primary" onClick={() => action(c.campaign_id, "trigger")}>
                      <Send size={12} /> Send All
                    </button>
                  )}
                  <button type="button" className="sm" onClick={() => action(c.campaign_id, "dry")}>Dry Run</button>
                  {canManage && (
                    <>
                      <button type="button" className="sm" title="Pause all routes" onClick={() => action(c.campaign_id, "pause")}><Pause size={12} /></button>
                      <button type="button" className="sm" title="Resume all routes" onClick={() => action(c.campaign_id, "resume")}><Play size={12} /></button>
                    </>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
