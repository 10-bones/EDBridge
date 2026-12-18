import React, { useEffect, useState } from "react";
import { Play, Pause, Eye, RefreshCw, Zap } from "lucide-react";
import { api } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

export const DashboardView: React.FC<Props> = ({ notify }) => {
  const [status, setStatus] = useState<any>(null);
  const [routes, setRoutes] = useState<any[]>([]);
  const [timers, setTimers] = useState<any[]>([]);
  const [history, setHistory] = useState<any[]>([]);
  const [output, setOutput] = useState<string>("Click Trigger Now or Dry Run on any route.");

  const load = async () => {
    try {
      const [st, rt, tm, hi] = await Promise.all([
        api("/api/v1/status"),
        api("/api/v1/routes"),
        api("/api/v1/timers"),
        api("/api/v1/history?limit=25"),
      ]);
      setStatus(st);
      setRoutes(rt.routes || []);
      setTimers(tm.timers || []);
      setHistory(hi.history || []);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
    const id = setInterval(load, 5000);
    return () => clearInterval(id);
  }, []);

  const trigger = async (routeId: string, dryRun: boolean) => {
    try {
      const res = await api(`/api/v1/routes/${encodeURIComponent(routeId)}/trigger`, {
        method: "POST",
        body: JSON.stringify({ force: true, dry_run: dryRun }),
      });
      setOutput(JSON.stringify(res, null, 2));
      notify(`${routeId}: ${res.status}`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const toggle = async (routeId: string, paused: boolean) => {
    try {
      await api(`/api/v1/routes/${encodeURIComponent(routeId)}/${paused ? "resume" : "pause"}`, { method: "POST" });
      notify(`${routeId} ${paused ? "resumed" : "paused"}`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const fireTimer = async (timerId: string) => {
    try {
      await api(`/api/v1/timers/${encodeURIComponent(timerId)}/fire`, { method: "POST" });
      notify("Timer fired");
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Dashboard</h1>
          <p>{status ? `${status.name} v${status.version} • uptime ${status.uptime_seconds}s` : "Loading..."}</p>
        </div>
        <button onClick={load}><RefreshCw size={14} /> Refresh</button>
      </div>

      <div className="grid-4">
        <div className="card stat-card"><div className="stat-label">Plugins</div><div className="stat-value">{status?.plugins ?? "-"}</div></div>
        <div className="card stat-card"><div className="stat-label">Data Sources</div><div className="stat-value">{status?.targets ?? "-"}</div></div>
        <div className="card stat-card"><div className="stat-label">Routes</div><div className="stat-value">{status?.routes ?? "-"}</div></div>
        <div className="card stat-card"><div className="stat-label">Active Timers</div><div className="stat-value">{status?.timers ?? "-"}</div></div>
      </div>

      <div className="card">
        <h2>Routes & Manual Triggers</h2>
        {routes.length === 0 ? (
          <p className="muted">No routes configured yet. Build a template in Report Builder and save it in Routes & Schedules.</p>
        ) : (
          <table>
            <thead><tr><th>Route</th><th>Mode</th><th>Schedule / Debounce</th><th>Targets</th><th>Status</th><th>Actions</th></tr></thead>
            <tbody>
              {routes.map((r) => {
                const sched = r.cron || (r.interval_seconds ? `every ${r.interval_seconds}s` : "") || (r.debounce_seconds ? `debounce ${r.debounce_seconds}s` : "immediate");
                const st = !r.enabled ? "disabled" : r.paused ? "paused" : "active";
                return (
                  <tr key={r.route_id}>
                    <td><b>{r.route_id}</b></td>
                    <td>{r.mode}{r.mode === "timed" ? ` (${r.action})` : ""}</td>
                    <td><code>{sched}</code></td>
                    <td>{(r.destinations || []).join(", ") || "-"}</td>
                    <td><span className={`badge b-${st}`}>{st}</span></td>
                    <td>
                      <div className="row">
                        <button className="primary sm" onClick={() => trigger(r.route_id, false)}><Play size={12} /> Trigger</button>
                        <button className="sm" onClick={() => trigger(r.route_id, true)}><Eye size={12} /> Dry Run</button>
                        <button className="sm" onClick={() => toggle(r.route_id, r.paused)}>
                          {r.paused ? <><Play size={12} /> Resume</> : <><Pause size={12} /> Pause</>}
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

      <div className="grid-2">
        <div className="card">
          <h2>Active Timers</h2>
          {timers.length === 0 ? <p className="muted">No active timers.</p> : (
            <div style={{ overflowX: "auto" }}>
              <table>
              <thead><tr><th>Name</th><th>Owner</th><th>Schedule</th><th>Next (UTC)</th><th>Runs</th><th></th></tr></thead>
              <tbody>
                {timers.map((t) => (
                  <tr key={t.timer_id}>
                    <td>{t.name}</td>
                    <td className="muted">{t.owner_id}</td>
                    <td><code>{t.schedule_spec}</code></td>
                    <td>{t.next_run_at ? t.next_run_at.replace("T", " ").slice(0, 19) : "-"}</td>
                    <td>{t.run_count}</td>
                    <td><button className="sm" onClick={() => fireTimer(t.timer_id)}><Zap size={12} /> Fire</button></td>
                  </tr>
                ))}
              </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="card">
          <h2>Last Action / Dry-Run Output</h2>
          <pre className="code-box">{output}</pre>
        </div>
      </div>

      <div className="card">
        <h2>Recent Run History</h2>
        {history.length === 0 ? <p className="muted">No runs recorded yet.</p> : (
          <table>
            <thead><tr><th>Time (UTC)</th><th>Route</th><th>Trigger</th><th>Status</th><th>In / Out</th><th>Duration</th><th>Error</th></tr></thead>
            <tbody>
              {history.map((h) => (
                <tr key={h.run_id}>
                  <td>{(h.created_at || "").replace("T", " ").slice(0, 19)}</td>
                  <td>{h.route_id}</td>
                  <td>{h.trigger_mode}</td>
                  <td><span className={`badge b-${h.status}`}>{h.status}</span></td>
                  <td>{h.events_in} / {h.messages_out}</td>
                  <td>{Number(h.duration_ms || 0).toFixed(1)} ms</td>
                  <td className="muted">{h.error || "-"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};
