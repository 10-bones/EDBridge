import React, { useEffect, useRef, useState } from "react";
import { Plus, Save, Trash2 } from "lucide-react";
import { api, AuthUser, CATEGORY_LABELS, hasPerm } from "../api";
import { RouteSimulatorPanel, type SimEventInput } from "../components/RouteSimulatorPanel";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  activeCampaignId?: string;
  initialSimEvent?: SimEventInput | null;
  onConsumeSimEvent?: () => void;
}

const CRON_PRESETS = [
  { label: "Every 15 min", value: "*/15 * * * *" },
  { label: "Hourly", value: "0 * * * *" },
  { label: "Every 6 hours", value: "0 */6 * * *" },
  { label: "Daily 00:00 UTC", value: "0 0 * * *" },
  { label: "Weekly Thu 07:00 UTC (ED Tick)", value: "0 7 * * 4" },
];

function makeEmptyDraft(campaignId?: string | null) {
  return {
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
    destination_groups: [],
    campaign_id: campaignId || null,
    post_mode: "create",
    update_key: "",
  };
}

type GlobToken =
  | { kind: "star" }
  | { kind: "any" }
  | { kind: "lit"; ch: string }
  | { kind: "class"; negate: boolean; chars: Set<string>; ranges: Array<[string, string]> };

/**
 * Compile a Python `fnmatch.fnmatchcase`-compatible glob pattern into flat tokens in O(P).
 * Operates on Unicode code points (matching Python strings) and supports `*`, `?`, and
 * `[seq]` / `[!seq]` (literal `^` is NOT negation in Python fnmatch).
 */
function compileGlob(pattern: string): GlobToken[] {
  const charsIn = Array.from(pattern);
  const n = charsIn.length;
  // Precompute the rightmost ']' index once so unmatched '[' never rescans the tail.
  let lastClose = -1;
  for (let idx = n - 1; idx >= 0; idx -= 1) {
    if (charsIn[idx] === "]") {
      lastClose = idx;
      break;
    }
  }
  const tokens: GlobToken[] = [];
  let i = 0;
  while (i < n) {
    const ch = charsIn[i];
    if (ch === "*") {
      while (i < n && charsIn[i] === "*") i += 1;
      tokens.push({ kind: "star" });
      continue;
    }
    if (ch === "?") {
      tokens.push({ kind: "any" });
      i += 1;
      continue;
    }
    if (ch === "[") {
      let j = i + 1;
      let negate = false;
      if (j < n && charsIn[j] === "!") {
        negate = true;
        j += 1;
      }
      const firstIdx = j;
      let closeIdx = -1;
      if (lastClose > firstIdx) {
        let scan = firstIdx + 1;
        while (scan <= lastClose) {
          if (charsIn[scan] === "]") {
            closeIdx = scan;
            break;
          }
          scan += 1;
        }
      }
      if (closeIdx !== -1) {
        const chars = new Set<string>();
        const ranges: Array<[string, string]> = [];
        let k = firstIdx;
        while (k < closeIdx) {
          if (k + 2 < closeIdx && charsIn[k + 1] === "-") {
            ranges.push([charsIn[k], charsIn[k + 2]]);
            k += 3;
          } else {
            chars.add(charsIn[k]);
            k += 1;
          }
        }
        tokens.push({ kind: "class", negate, chars, ranges });
        i = closeIdx + 1;
        continue;
      }
      tokens.push({ kind: "lit", ch: "[" });
      i += 1;
      continue;
    }
    tokens.push({ kind: "lit", ch });
    i += 1;
  }
  return tokens;
}

function tokenMatchesChar(tok: GlobToken, ch: string): boolean {
  if (tok.kind === "any") return true;
  if (tok.kind === "lit") return tok.ch === ch;
  if (tok.kind === "class") {
    let hit = tok.chars.has(ch);
    if (!hit) {
      const cp = ch.codePointAt(0) ?? -1;
      for (const [lo, hi] of tok.ranges) {
        const loCp = lo.codePointAt(0) ?? -1;
        const hiCp = hi.codePointAt(0) ?? -1;
        if (cp >= loCp && cp <= hiCp) {
          hit = true;
          break;
        }
      }
    }
    return tok.negate ? !hit : hit;
  }
  return false;
}

/**
 * Compiled, bounded Python `fnmatch.fnmatchcase`-compatible glob matcher with zero regex
 * backtracking, Unicode code-point indexing, and O(P) character-class compilation.
 */
function matchesGlob(value: string, pattern: string): boolean {
  const valChars = Array.from(value);
  const patChars = Array.from(pattern);
  if (patChars.length > 256 || valChars.length > 512) return value === pattern;
  const tokens = compileGlob(pattern);
  let vi = 0;
  let ti = 0;
  let starTi = -1;
  let starVi = 0;

  while (vi < valChars.length) {
    const tok = ti < tokens.length ? tokens[ti] : null;
    if (tok && tok.kind === "star") {
      starTi = ti + 1;
      starVi = vi;
      ti += 1;
    } else if (tok && tokenMatchesChar(tok, valChars[vi])) {
      vi += 1;
      ti += 1;
    } else if (starTi !== -1) {
      starVi += 1;
      vi = starVi;
      ti = starTi;
    } else {
      return false;
    }
  }
  while (ti < tokens.length && tokens[ti].kind === "star") ti += 1;
  return ti === tokens.length;
}

function effectiveRouteCampaign(
  id: string,
  route: any,
  campaigns: any[],
): string | null {
  if (route?.campaign_id) return String(route.campaign_id);
  const owner = (campaigns || []).find((c: any) => Array.isArray(c?.routes) && c.routes.includes(id));
  return owner ? String(owner.campaign_id) : null;
}

export const RoutesView: React.FC<Props> = ({
  notify,
  user,
  activeCampaignId,
  initialSimEvent,
  onConsumeSimEvent,
}) => {
  const [resources, setResources] = useState<any>({ targets: [], destinations: [], destination_groups: {}, campaigns: [] });
  const [routesMap, setRoutesMap] = useState<Record<string, any>>({});
  const [routesLoaded, setRoutesLoaded] = useState<boolean>(false);
  const [catalog, setCatalog] = useState<any>({});
  const [routeId, setRouteId] = useState("new_route");
  const pendingSimEventRef = useRef<any>(null);
  const prevActiveCampaignRef = useRef<string>(activeCampaignId);
  const [draft, setDraft] = useState<any>(() => makeEmptyDraft(activeCampaignId));

  const load = async () => {
    try {
      const [res, sc, rtRes] = await Promise.all([
        api("/api/v1/resources"),
        api("/api/v1/schemas"),
        api("/api/v1/routes"),
      ]);
      setResources(res);
      setCatalog(sc);
      const map: Record<string, any> = {};
      for (const r of rtRes.routes || []) {
        map[r.route_id] = r;
      }
      setRoutesMap(map);
      setRoutesLoaded(true);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  // Reconcile route selection ONLY when the workspace activeCampaignId actually transitions,
  // preserving intentional edits to an unsaved draft's own campaign selector.
  useEffect(() => {
    if (prevActiveCampaignRef.current === activeCampaignId) return;
    prevActiveCampaignRef.current = activeCampaignId;
    if (!activeCampaignId) return;
    const currentSaved = routesMap[routeId];
    if (currentSaved) {
      const ownerCid = effectiveRouteCampaign(routeId, currentSaved, resources.campaigns || []);
      if (ownerCid !== activeCampaignId) {
        setRouteId("new_route");
        setDraft(makeEmptyDraft(activeCampaignId));
      }
    } else if (draft.campaign_id !== activeCampaignId) {
      // Reset unsaved draft cleanly so incompatible targets/destinations/templates don't carry over
      setDraft(makeEmptyDraft(activeCampaignId));
    }
  }, [activeCampaignId, resources.campaigns, routesMap, routeId, draft.campaign_id]);

  // Stash incoming simulator event before child consumes it so route auto-selection
  // still works after /api/v1/routes finishes loading.
  useEffect(() => {
    if (initialSimEvent?.event) {
      pendingSimEventRef.current = initialSimEvent.event;
    }
  }, [initialSimEvent]);

  // When arriving from Raw Event Inspector with an event and no route loaded yet,
  // auto-select the best matching visible saved route using wildcard-aware matching.
  useEffect(() => {
    if (!routesLoaded) return;
    const incoming = pendingSimEventRef.current;
    if (!incoming) return;
    pendingSimEventRef.current = null;
    if (routesMap[routeId] || draft.formatter) return;
    const ids = Object.keys(routesMap).filter((id) => {
      if (!activeCampaignId) return true;
      return effectiveRouteCampaign(id, routesMap[id], resources.campaigns || []) === activeCampaignId;
    });
    if (ids.length === 0) return;
    const evType = typeof incoming?.event_type === "string" ? incoming.event_type : "";
    const evTarget = typeof incoming?.target_id === "string" ? incoming.target_id : "";
    const preferred =
      ids.find((id) => {
        const r = routesMap[id];
        const tOk = !r.targets?.length || (Boolean(evTarget) && r.targets.includes(evTarget));
        const patterns: string[] = r.filters?.event_types || [];
        const eOk =
          patterns.length === 0 || (Boolean(evType) && patterns.some((p) => matchesGlob(evType, p)));
        return tOk && eOk;
      }) || ids[0];
    setRouteId(preferred);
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
      destination_groups: [],
      campaign_id: null,
      post_mode: "create",
      ...routesMap[preferred],
    });
  }, [routesLoaded, routesMap, resources.campaigns, activeCampaignId, routeId, draft.formatter]);

  const toggleItem = (arr: string[], item: string) =>
    arr.includes(item) ? arr.filter((x) => x !== item) : [...arr, item];

  const save = async () => {
    const id = routeId.trim().replace(/\s+/g, "_");
    if (!id) return notify("Route ID required", true);
    if (!draft.formatter) return notify("Select a formatter/template", true);
    const payload = { ...draft };
    delete payload.route_id;
    delete payload.paused;
    delete payload.timer_id;
    if (!payload.campaign_id) delete payload.campaign_id;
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

  const routes = routesMap;
  const visibleRouteIds = Object.keys(routes).filter((id) => {
    if (!activeCampaignId) return true;
    const camp = (resources.campaigns || []).find((c: any) => c.campaign_id === activeCampaignId);
    return routes[id].campaign_id === activeCampaignId || Boolean(camp?.routes?.includes(id));
  });
  const targetsList: any[] = resources.targets || [];
  const destsList: any[] = resources.destinations || [];
  const destGroups: Record<string, any> = resources.destination_groups || {};
  const campaignsList: any[] = resources.campaigns || [];
  const formatters: string[] = catalog.formatters || [];
  const enrichers: string[] = catalog.enrichers || [];
  const traits = Object.keys(catalog.type_catalog?.traits || {});
  const canSave = hasPerm(user, "route.manage", draft.campaign_id || activeCampaignId || null);

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Routes & Schedules</h1>
          <p>Wire Data Sources (inputs) → Enrichers → Card Template → Targets (outputs) on a schedule or trigger.</p>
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
                  destination_groups: [],
                  campaign_id: null,
                  post_mode: "create",
                  ...routes[id],
                });
              }
            }}
          >
            <option value="">-- Edit existing route --</option>
            {visibleRouteIds.map((id) => <option key={id} value={id}>{id}</option>)}
          </select>
          <button onClick={() => { setRouteId(`route_${Date.now().toString().slice(-4)}`); setDraft((d: any) => ({ ...d, campaign_id: activeCampaignId || null })); }}>
            <Plus size={14} /> New
          </button>
          <button className="primary" onClick={save} disabled={!canSave} title={canSave ? "" : "Missing route.manage permission"}><Save size={14} /> Save & Reload</button>
          {routes[routeId] && <button className="danger" onClick={() => remove(routeId)} disabled={!canSave}><Trash2 size={14} /></button>}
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
          {campaignsList.length > 0 && (
            <label className="field" style={{ flex: 0.9 }}>
              <span>Campaign</span>
              <select value={draft.campaign_id || ""} onChange={(e) => setDraft({ ...draft, campaign_id: e.target.value || null })}>
                <option value="">(None / Global)</option>
                {campaignsList.map((c) => <option key={c.campaign_id} value={c.campaign_id}>{c.name || c.campaign_id}</option>)}
              </select>
            </label>
          )}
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
            <h3>Data Sources (Inputs)</h3>
            {targetsList.length === 0 ? <p className="muted">No accessible data sources. Add them in Configuration → Data Sources first.</p> : targetsList.map((t) => (
              <label className="check" key={t.target_id}>
                <input type="checkbox" checked={(draft.targets || []).includes(t.target_id)} onChange={() => setDraft({ ...draft, targets: toggleItem(draft.targets || [], t.target_id) })} />
                {t.target_id} <span className="tag">{t.plugin}</span>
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
            <h3>Targets (Outputs)</h3>
            {destsList.length === 0 ? <p className="muted">No accessible targets. Add them in Configuration → Targets first.</p> : destsList.map((d) => (
              <label className="check" key={d.destination_id}>
                <input type="checkbox" checked={(draft.destinations || []).includes(d.destination_id)} onChange={() => setDraft({ ...draft, destinations: toggleItem(draft.destinations || [], d.destination_id) })} />
                {d.destination_id} <span className="tag">{CATEGORY_LABELS[d.category] || d.category}</span>
              </label>
            ))}

            {Object.keys(destGroups).length > 0 && (
              <>
                <h3 style={{ marginTop: "0.75rem" }}>Target Bundles</h3>
                {Object.entries(destGroups).map(([gid, g]: [string, any]) => (
                  <label className="check" key={gid}>
                    <input type="checkbox" checked={(draft.destination_groups || []).includes(gid)} onChange={() => setDraft({ ...draft, destination_groups: toggleItem(draft.destination_groups || [], gid) })} />
                    {g.name || gid} <span className="tag">{(g.destinations || []).join(", ") || "empty"}</span>
                  </label>
                ))}
              </>
            )}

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
                placeholder="sensor.reading, webhook.*"
              />
            </label>
            {(() => {
              const tplTarget = catalog.templates?.[draft.formatter]?.target_type;
              const currentFilters: string[] = draft.filters?.event_types || [];
              if (!tplTarget || currentFilters.includes(tplTarget)) return null;
              return (
                <div className="row" style={{ gap: "0.4rem", marginTop: "-0.35rem", marginBottom: "0.65rem" }}>
                  <span className="muted" style={{ fontSize: "0.74rem" }}>
                    Selected template targets <code>{tplTarget}</code>
                  </span>
                  <button
                    type="button"
                    className="sm"
                    onClick={() =>
                      setDraft({
                        ...draft,
                        filters: {
                          ...draft.filters,
                          event_types: [...currentFilters, tplTarget],
                        },
                      })
                    }
                  >
                    + Apply Trigger Filter
                  </button>
                </div>
              );
            })()}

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

      <RouteSimulatorPanel
        routeId={routeId}
        draft={draft}
        savedRoute={routes[routeId]}
        catalog={catalog}
        user={user}
        activeCampaignId={activeCampaignId}
        notify={notify}
        initialSimEvent={initialSimEvent}
        onConsumeSimEvent={onConsumeSimEvent}
      />
    </div>
  );
};
