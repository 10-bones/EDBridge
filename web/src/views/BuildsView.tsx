import React, { useEffect, useState } from "react";
import { RefreshCw, ShoppingCart, Code, CheckCircle, AlertTriangle, XCircle } from "lucide-react";
import { api } from "../api";
import { RawDataExplorer } from "../components/RawDataExplorer";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

export const BuildsView: React.FC<Props> = ({ notify }) => {
  const [targets, setTargets] = useState<any[]>([]);
  const [builds, setBuilds] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState("");
  const [showRawId, setShowRawId] = useState<string | null>(null);

  // Interactive market finder options
  const [shipSize, setShipSize] = useState("large");
  const [maxDistance, setMaxDistance] = useState(50);
  const [noSurface, setNoSurface] = useState(false);
  const [noFC, setNoFC] = useState(true);
  const [requireNeed, setRequireNeed] = useState(false);

  const fetchAll = async (tlist?: any[]) => {
    setLoading(true);
    try {
      const list = tlist ?? (await api("/api/v1/targets")).targets ?? [];
      setTargets(list);
      const rcTargets = list.filter((t: any) => t.enabled && String(t.plugin).startsWith("raven_colonial.") && t.plugin !== "raven_colonial.fc");
      const collected: any[] = [];
      const seenIds = new Set<string>();
      for (const t of rcTargets) {
        try {
          const res = await api(`/api/v1/targets/${encodeURIComponent(t.target_id)}/poll`, { method: "POST" });
          for (const ev of res.events || []) {
            const bid = ev.data?.buildId || ev.event_id;
            if (!seenIds.has(bid)) {
              seenIds.add(bid);
              collected.push(ev);
            }
          }
        } catch (err: any) {
          notify(`Failed polling ${t.target_id}: ${err.message}`, true);
        }
      }
      setBuilds(collected);
      if (collected.length === 0 && rcTargets.length > 0) {
        notify("No active builds returned for your Raven Colonial targets.");
      }
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAll();
  }, []);

  const refreshMarkets = async (buildId: string) => {
    setLoading(true);
    try {
      const res = await api("/api/v1/plugins/raven_colonial/actions/find_markets", {
        method: "POST",
        body: JSON.stringify({
          buildId,
          options: { shipSize, maxDistance, noSurface, noFC, requireNeed },
        }),
      });
      setBuilds((prev) =>
        prev.map((ev) =>
          ev.data?.buildId === buildId
            ? {
                ...ev,
                data: {
                  ...ev.data,
                  markets: res.markets,
                  fcCargo: res.fcCargo,
                  shoppingList: res.shoppingList,
                },
              }
            : ev
        )
      );
      notify("Updated markets");
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  const rcTargetCount = targets.filter((t) => t.enabled && String(t.plugin).startsWith("raven_colonial.")).length;
  const q = search.trim().toLowerCase();

  return (
    <div>
      <div className="page-header">
        <div>
          <h1><ShoppingCart size={20} style={{ verticalAlign: "middle", marginRight: 6 }} />Active Builds & Markets</h1>
          <p>Live Raven Colonial progress, remaining materials, Fleet Carrier stock, and closest selling markets.</p>
        </div>
        <button className="primary" onClick={() => fetchAll()} disabled={loading}>
          <RefreshCw size={14} /> {loading ? "Fetching..." : "Fetch Live Data"}
        </button>
      </div>

      <div className="card">
        <h2>Market Finder Filters</h2>
        <div className="row">
          <label className="field" style={{ width: 140, marginBottom: 0 }}>
            <span>Ship Pad Size</span>
            <select value={shipSize} onChange={(e) => setShipSize(e.target.value)}>
              <option value="large">Large</option>
              <option value="medium">Medium</option>
              <option value="small">Small</option>
            </select>
          </label>
          <label className="field" style={{ width: 130, marginBottom: 0 }}>
            <span>Max Distance (LY)</span>
            <input type="number" min={1} max={500} value={maxDistance} onChange={(e) => setMaxDistance(Number(e.target.value))} />
          </label>
          <label className="field" style={{ flex: 1, minWidth: 180, marginBottom: 0 }}>
            <span>Filter Commodity</span>
            <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="e.g. steel, titanium, cmm..." />
          </label>
          <div style={{ paddingTop: "1rem" }} className="row">
            <label className="check" style={{ marginBottom: 0 }}>
              <input type="checkbox" checked={noSurface} onChange={(e) => setNoSurface(e.target.checked)} /> No surface
            </label>
            <label className="check" style={{ marginBottom: 0 }}>
              <input type="checkbox" checked={noFC} onChange={(e) => setNoFC(e.target.checked)} /> No Fleet Carriers
            </label>
            <label className="check" style={{ marginBottom: 0 }}>
              <input type="checkbox" checked={requireNeed} onChange={(e) => setRequireNeed(e.target.checked)} /> Full stock only
            </label>
          </div>
        </div>
      </div>

      {rcTargetCount === 0 && (
        <div className="warn-box">
          No Raven Colonial data sources are configured yet. Go to <b>Configuration → Data Sources</b> and add a <code>raven_colonial.cmdr</code>, <code>raven_colonial.project</code>, or <code>raven_colonial.system</code> source.
        </div>
      )}

      {builds.map((ev) => {
        const proj = ev.data?.project || {};
        const stats = ev.data?.stats;
        const shopping: any[] = (ev.data?.shoppingList || []).filter((r: any) => !q || r.commodity.toLowerCase().includes(q));
        const maxNeed = Number(proj.maxNeed || 0);
        const sumNeed = Number(proj.sumNeed || 0);
        const delivered = Math.max(0, maxNeed - sumNeed);
        const pct = proj.complete ? 100 : maxNeed > 0 ? (delivered / maxNeed) * 100 : 0;
        const isRaw = showRawId === proj.buildId;

        return (
          <div className="card" key={proj.buildId}>
            <div className="row-between" style={{ marginBottom: "0.6rem" }}>
              <div>
                <h2 style={{ margin: 0 }}>
                  {proj.buildName || proj.buildId}{" "}
                  <span className="tag">{proj.systemName}</span>{" "}
                  <span className="tag">{proj.buildType}</span>{" "}
                  <span className={`badge b-${proj.complete ? "ok" : "info"}`}>
                    {proj.complete ? "COMPLETE" : `${pct.toFixed(1)}%`}
                  </span>
                </h2>
                <div className="muted" style={{ fontSize: "0.8rem", marginTop: 2 }}>
                  Delivered: <b>{delivered.toLocaleString()}t</b> / {maxNeed.toLocaleString()}t • Remaining: <b>{sumNeed.toLocaleString()}t</b>
                  {proj.timeDue ? ` • Due: ${proj.timeDue.replace("T", " ").slice(0, 16)} UTC` : ""}
                </div>
              </div>
              <div className="row">
                <button className="sm" onClick={() => refreshMarkets(proj.buildId)} disabled={loading}>
                  <RefreshCw size={12} /> Refresh Markets
                </button>
                <button className="sm" onClick={() => setShowRawId(isRaw ? null : proj.buildId)}>
                  <Code size={12} /> {isRaw ? "Hide Raw" : "Raw Data"}
                </button>
              </div>
            </div>

            <div style={{ height: 8, background: "var(--bg)", borderRadius: 99, overflow: "hidden", marginBottom: "0.85rem", border: "1px solid var(--border)" }}>
              <div style={{ width: `${Math.min(100, pct)}%`, height: "100%", background: proj.complete ? "var(--ok)" : "var(--accent)" }} />
            </div>

            {isRaw ? (
              <RawDataExplorer data={ev} />
            ) : (
              <>
                {shopping.length === 0 ? (
                  <p className="muted">No remaining commodities matching filter.</p>
                ) : (
                  <div style={{ overflowX: "auto" }}>
                    <table>
                      <thead>
                        <tr>
                          <th>Commodity</th>
                          <th>Needed</th>
                          <th>In FCs</th>
                          <th>Net Needed</th>
                          <th>Closest Market</th>
                          <th>System</th>
                          <th>Dist (LY / LS)</th>
                          <th>Pad</th>
                          <th>Stock</th>
                          <th>Enough?</th>
                        </tr>
                      </thead>
                      <tbody>
                        {shopping.map((r) => {
                          const m = r.closestMarket;
                          return (
                            <tr key={r.commodity}>
                              <td><code>{r.commodity}</code></td>
                              <td>{r.needed.toLocaleString()}t</td>
                              <td className="muted">{r.inFC > 0 ? `${r.inFC.toLocaleString()}t` : "-"}</td>
                              <td><b>{r.netNeeded.toLocaleString()}t</b></td>
                              <td>{m ? `${m.stationName}${m.surface ? " (surface)" : ""}` : <span className="muted">None found</span>}</td>
                              <td className="muted">{m ? m.systemName : "-"}</td>
                              <td className="muted">{m ? `${m.distance} LY / ${Math.round(m.distanceToArrival).toLocaleString()} LS` : "-"}</td>
                              <td>{m ? <span className="tag">{m.padSize}</span> : "-"}</td>
                              <td>{m ? `${m.stock.toLocaleString()}t` : "-"}</td>
                              <td>
                                {r.netNeeded === 0 ? (
                                  <span className="badge b-ok"><CheckCircle size={11} /> In FC</span>
                                ) : !m ? (
                                  <span className="badge b-err"><XCircle size={11} /> None</span>
                                ) : m.hasEnough ? (
                                  <span className="badge b-ok"><CheckCircle size={11} /> Yes</span>
                                ) : (
                                  <span className="badge b-warn"><AlertTriangle size={11} /> Partial</span>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}

                {stats?.cmdrs && Object.keys(stats.cmdrs).length > 0 && (
                  <div style={{ marginTop: "0.75rem", fontSize: "0.8rem" }} className="muted">
                    <b>Top Haulers:</b>{" "}
                    {Object.entries(stats.cmdrs as Record<string, number>)
                      .sort((a, b) => b[1] - a[1])
                      .slice(0, 6)
                      .map(([c, amt]) => `${c} (${amt.toLocaleString()}t)`)
                      .join(" • ")}
                  </div>
                )}
              </>
            )}
          </div>
        );
      })}
    </div>
  );
};
