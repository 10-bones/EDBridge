import React, { useEffect, useState } from "react";
import { Plus, Save, Trash2 } from "lucide-react";
import { api } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

const CRON_PRESETS = [
  { label: "Every 15 min", value: "*/15 * * * *" },
  { label: "Hourly", value: "0 * * * *" },
  { label: "Every 6 hours", value: "0 */6 * * *" },
  { label: "Daily 00:00 UTC", value: "0 0 * * *" },
  { label: "Weekly Thu 07:00 UTC (ED Tick)", value: "0 7 * * 4" },
];

export const RoutesView: React.FC<Props> = ({ notify }) => {
  const [config, setConfig] = useState<any>({});
  const [catalog, setCatalog] = useState<any>({});
  const [routeId, setRouteId] = useState("new_route");
  const [draft, setDraft] = useState<any>({
    mode: "event_driven",
    enabled: true,
    action: "poll",
    cron: "0 * * * *",
    interval_seconds: null,
    debounce_seconds: 15,
    only_if_changed: true,
    targets: [],
    filters: { event_types: [], has_traits: [] },
    enrichers: [],
    formatter: "",
    destinations: [],
    post_mode: "create",
    update_key: "",
  });

  const load = async () => {
    try {
      const [cfgRes, sc] = await Promise.all([api("/api/v1/config"), api("/api/v1/schemas")]);
      setConfig(cfgRes.config || {});
      setCatalog(sc);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const toggleItem = (arr: string[], item: string) =>
    arr.includes(item) ? arr.filter((x) => x !== item) : [...arr, item];

  const save = async () => {
    const id = routeId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Route ID required", true);
    if (!draft.formatter) return notify("Select a formatter/template", true);
    const payload = { ...draft };
    if (payload.mode !== "timed") {
      delete payload.cron;
      delete payload.interval_seconds;
    } else if (payload.cron) {
      delete payload.interval_seconds;
    }
    try {
      await api(`/api/v1/config/routes/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      notify(`Saved route '${id}' and reloaded`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const remove = async (id: string) => {
    try {
      await api(`/api/v1/config/routes/${encodeURIComponent(id)}`, { method: "DELETE" });
      notify(`Deleted route '${id}'`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const routes = config.routes || {};
  const targetIds = Object.keys(config.targets || {});
  const destIds = Object.keys(config.destinations || {});
  const formatters: string[] = catalog.formatters || [];
  const enrichers: string[] = catalog.enrichers || [];
  const traits = Object.keys(catalog.type_catalog?.traits || {});

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Routes & Schedules</h1>
          <p>Assign any Report Template or formatter to servers as event-driven, timed, or manual posts.</p>
        </div>
        <div className="row">
          <select
            style={{ width: 200 }}
            value={routes[routeId] ? routeId : ""}
            onChange={(e) => {
              const id = e.target.value;
              if (id && routes[id]) {
                setRouteId(id);
                setDraft({
                  mode: "event_driven",
                  enabled: true,
                  action: "poll",
                  debounce_seconds: 0,
                  only_if_changed: false,
                  targets: [],
                  filters: { event_types: [], has_traits: [] },
                  enrichers: [],
                  destinations: [],
                  post_mode: "create",
                  ...routes[id],
                });
              }
            }}
          >
            <option value="">-- Edit existing route --</option>
            {Object.keys(routes).map((id) => <option key={id} value={id}>{id}</option>)}
          </select>
          <button onClick={() => { setRouteId(`route_${Date.now().toString().slice(-4)}`); }}>
            <Plus size={14} /> New
          </button>
          <button className="primary" onClick={save}><Save size={14} /> Save & Reload</button>
          {routes[routeId] && <button className="danger" onClick={() => remove(routeId)}><Trash2 size={14} /></button>}
        </div>
      </div>

      <div className="card">
        <div className="row">
          <label className="field" style={{ flex: 1 }}>
            <span>Route ID *</span>
            <input value={routeId} onChange={(e) => setRouteId(e.target.value)} />
          </label>
          <label className="field" style={{ flex: 1 }}>
            <span>Mode</span>
            <select value={draft.mode} onChange={(e) => setDraft({ ...draft, mode: e.target.value })}>
              <option value="event_driven">Event-Driven (realtime / debounced)</option>
              <option value="timed">Scheduled / Timed (cron or interval)</option>
              <option value="manual">Manual only (button / CLI)</option>
            </select>
          </label>
          <label className="field" style={{ flex: 1 }}>
            <span>Formatter / Saved Template *</span>
            <select value={draft.formatter} onChange={(e) => setDraft({ ...draft, formatter: e.target.value })}>
              <option value="">-- Select --</option>
              {formatters.map((f) => <option key={f} value={f}>{f}</option>)}
            </select>
          </label>
        </div>

        <label className="check">
          <input type="checkbox" checked={draft.enabled !== false} onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })} />
          Enabled
        </label>

        {draft.mode === "event_driven" && (
          <label className="field" style={{ maxWidth: 240 }}>
            <span>Debounce seconds (0 = immediate)</span>
            <input type="number" min={0} value={draft.debounce_seconds ?? 0} onChange={(e) => setDraft({ ...draft, debounce_seconds: Number(e.target.value) })} />
          </label>
        )}

        {draft.mode === "timed" && (
          <div className="row">
            <label className="field" style={{ width: 160 }}>
              <span>Timed Action</span>
              <select value={draft.action} onChange={(e) => setDraft({ ...draft, action: e.target.value })}>
                <option value="poll">Poll targets</option>
                <option value="digest">Flush event digest</option>
              </select>
            </label>
            <label className="field" style={{ flex: 1 }}>
              <span>Cron (UTC)</span>
              <input value={draft.cron || ""} onChange={(e) => setDraft({ ...draft, cron: e.target.value })} placeholder="0 * * * *" />
            </label>
            <label className="field" style={{ width: 220 }}>
              <span>Preset</span>
              <select value="" onChange={(e) => e.target.value && setDraft({ ...draft, cron: e.target.value })}>
                <option value="">Pick preset...</option>
                {CRON_PRESETS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
              </select>
            </label>
            <label className="check" style={{ marginTop: "1rem" }}>
              <input type="checkbox" checked={Boolean(draft.only_if_changed)} onChange={(e) => setDraft({ ...draft, only_if_changed: e.target.checked })} />
              Only if changed
            </label>
          </div>
        )}

        <div className="grid-2" style={{ marginTop: "0.75rem" }}>
          <div>
            <h3>Source Targets</h3>
            {targetIds.length === 0 ? <p className="muted">Add targets in Configuration first.</p> : targetIds.map((t) => (
              <label className="check" key={t}>
                <input type="checkbox" checked={(draft.targets || []).includes(t)} onChange={() => setDraft({ ...draft, targets: toggleItem(draft.targets || [], t) })} />
                {t} <span className="tag">{config.targets[t].plugin}</span>
              </label>
            ))}

            <h3 style={{ marginTop: "0.85rem" }}>Enrichers</h3>
            {enrichers.map((en) => (
              <label className="check" key={en}>
                <input type="checkbox" checked={(draft.enrichers || []).includes(en)} onChange={() => setDraft({ ...draft, enrichers: toggleItem(draft.enrichers || [], en) })} />
                {en}
              </label>
            ))}
          </div>

          <div>
            <h3>Destination Servers</h3>
            {destIds.length === 0 ? <p className="muted">Add destinations in Configuration first.</p> : destIds.map((d) => (
              <label className="check" key={d}>
                <input type="checkbox" checked={(draft.destinations || []).includes(d)} onChange={() => setDraft({ ...draft, destinations: toggleItem(draft.destinations || [], d) })} />
                {d} <span className="tag">{config.destinations[d].plugin}</span>
              </label>
            ))}

            <label className="field" style={{ marginTop: "0.85rem" }}>
              <span>Event Types Filter (comma-separated, wildcards ok)</span>
              <input
                value={(draft.filters?.event_types || []).join(", ")}
                onChange={(e) =>
                  setDraft({
                    ...draft,
                    filters: {
                      ...draft.filters,
                      event_types: e.target.value.split(",").map((s) => s.trim()).filter(Boolean),
                    },
                  })
                }
                placeholder="ed.journal.ColonisationContribution, ravencolonial.*"
              />
            </label>

            <h3>Require Core Traits (optional)</h3>
            <div className="row">
              {traits.map((tr) => (
                <label className="check" key={tr}>
                  <input
                    type="checkbox"
                    checked={(draft.filters?.has_traits || []).includes(tr)}
                    onChange={() =>
                      setDraft({
                        ...draft,
                        filters: {
                          ...draft.filters,
                          has_traits: toggleItem(draft.filters?.has_traits || [], tr),
                        },
                      })
                    }
                  />
                  {tr}
                </label>
              ))}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
