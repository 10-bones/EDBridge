import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, Check, Package, Play, Pause, Eye, Radio, RefreshCw, RotateCcw, Send, ShieldAlert, X, Zap } from "lucide-react";
import { api, AuthUser, hasPerm } from "../api";
import { subscribeStudioStream, type StreamStatus } from "../sse";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  packsCount?: number;
  onOpenPackStore?: () => void;
  onOpenDeliveries?: (tab: "outbox" | "history") => void;
  onCountsChange?: (counts: { pending: number; dead_letter: number; uncertain: number }) => void;
}

export const DashboardView: React.FC<Props> = ({
  notify,
  user,
  packsCount,
  onOpenPackStore,
  onOpenDeliveries,
  onCountsChange,
}) => {
  const [status, setStatus] = useState<any>(null);
  const [routes, setRoutes] = useState<any[]>([]);
  const [timers, setTimers] = useState<any[]>([]);
  const [history, setHistory] = useState<any[]>([]);
  const [deliveries, setDeliveries] = useState<any[]>([]);
  const [deliveriesErr, setDeliveriesErr] = useState<string>("");
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const [reconcileExtIds, setReconcileExtIds] = useState<Record<string, string>>({});
  const [output, setOutput] = useState<string>("Click Trigger Now or Dry Run on any route.");
  const [streamStatus, setStreamStatus] = useState<StreamStatus>("connecting");
  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const refreshDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const unsubscribeRef = useRef<(() => void) | null>(null);
  const hasConnectedOnceRef = useRef(false);
  const authStoppedRef = useRef(false);
  const mountedRef = useRef(true);
  const loadGenRef = useRef(0);

  const isAdmin = !user || user.role === "admin";
  const canSend = isAdmin || hasPerm(user, "card.send");
  const canManageRoutes = isAdmin || hasPerm(user, "route.manage");

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadGenRef.current += 1;
    };
  }, []);

  const stopOnAuthFailure = () => {
    authStoppedRef.current = true;
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (refreshDebounceRef.current) {
      clearTimeout(refreshDebounceRef.current);
      refreshDebounceRef.current = null;
    }
    if (unsubscribeRef.current) {
      const unsub = unsubscribeRef.current;
      unsubscribeRef.current = null;
      unsub();
    }
    if (mountedRef.current) setStreamStatus("polling");
  };

  const load = async () => {
    if (authStoppedRef.current || !mountedRef.current) return;
    const gen = ++loadGenRef.current;
    try {
      const [st, rt, tm, hi] = await Promise.all([
        api("/api/v1/status"),
        api("/api/v1/routes"),
        api("/api/v1/timers"),
        api("/api/v1/history?limit=25"),
      ]);
      if (!mountedRef.current || loadGenRef.current !== gen) return;
      setStatus(st);
      setRoutes(rt.routes || []);
      setTimers(tm.timers || []);
      setHistory(hi.history || []);
      try {
        const dl = await api("/api/v1/deliveries?limit=25");
        if (!mountedRef.current || loadGenRef.current !== gen) return;
        setDeliveries(dl.deliveries || []);
        setDeliveriesErr("");
        if (dl.counts) {
          onCountsChange?.({
            pending: Number(dl.counts.pending ?? 0),
            dead_letter: Number(dl.counts.dead_letter ?? 0),
            uncertain: Number(dl.counts.uncertain ?? 0),
          });
        }
      } catch (dlErr: any) {
        if (!mountedRef.current || loadGenRef.current !== gen) return;
        if (dlErr?.status === 401) {
          stopOnAuthFailure();
        }
        setDeliveries([]);
        setDeliveriesErr(dlErr?.message || "Failed to load delivery retry queue");
      }
    } catch (err: any) {
      if (!mountedRef.current || loadGenRef.current !== gen) return;
      if (err?.status === 401) {
        stopOnAuthFailure();
      }
      notify(err.message, true);
    }
  };

  const loadRef = useRef(load);
  loadRef.current = load;

  const scheduleLiveRefresh = () => {
    if (authStoppedRef.current || refreshDebounceRef.current) return;
    refreshDebounceRef.current = setTimeout(() => {
      refreshDebounceRef.current = null;
      if (!authStoppedRef.current && mountedRef.current) void loadRef.current();
    }, 250);
  };

  useEffect(() => {
    void load();
    const unsubscribe = subscribeStudioStream({
      onStatusChange: (next) => setStreamStatus(next),
      onConnected: () => {
        if (hasConnectedOnceRef.current) {
          scheduleLiveRefresh();
        }
        hasConnectedOnceRef.current = true;
      },
      onRefresh: () => scheduleLiveRefresh(),
      onEvent: () => scheduleLiveRefresh(),
      onAuthError: (code) => {
        if (code === 401) stopOnAuthFailure();
      },
    });
    unsubscribeRef.current = unsubscribe;
    return () => {
      if (unsubscribeRef.current) {
        unsubscribeRef.current();
        unsubscribeRef.current = null;
      }
      if (refreshDebounceRef.current) {
        clearTimeout(refreshDebounceRef.current);
        refreshDebounceRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (authStoppedRef.current) return;
    // Use 30s safety heartbeat when SSE is live, or 5s polling fallback otherwise.
    const intervalMs = streamStatus === "live" ? 30000 : 5000;
    pollTimerRef.current = setInterval(() => {
      if (!authStoppedRef.current && mountedRef.current) void loadRef.current();
    }, intervalMs);
    return () => {
      if (pollTimerRef.current) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [streamStatus]);

  const trigger = async (routeId: string, dryRun: boolean) => {
    try {
      const res = await api(`/api/v1/routes/${encodeURIComponent(routeId)}/trigger`, {
        method: "POST",
        body: JSON.stringify({ force: true, dry_run: dryRun }),
      });
      setOutput(JSON.stringify(res, null, 2));
      notify(`${routeId}: ${res.status}`);
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
    }
  };

  const toggle = async (routeId: string, paused: boolean) => {
    try {
      await api(`/api/v1/routes/${encodeURIComponent(routeId)}/${paused ? "resume" : "pause"}`, { method: "POST" });
      notify(`${routeId} ${paused ? "resumed" : "paused"}`);
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
    }
  };

  const fireTimer = async (timerId: string) => {
    try {
      await api(`/api/v1/timers/${encodeURIComponent(timerId)}/fire`, { method: "POST" });
      notify("Timer fired");
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
    }
  };

  const retryDelivery = async (deliveryId: string) => {
    setRetryingId(deliveryId);
    try {
      const res = await api(`/api/v1/deliveries/${encodeURIComponent(deliveryId)}/retry`, {
        method: "POST",
      });
      setOutput(JSON.stringify(res, null, 2));
      if (res.ok) {
        notify("Delivery retry succeeded");
      } else {
        notify(`Retry failed: ${res.receipt?.error || "still failing"}`, true);
      }
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
      if (err?.status === 409 || err?.status === 400) {
        void loadRef.current();
      }
    } finally {
      if (mountedRef.current) setRetryingId(null);
    }
  };

  const dismissDelivery = async (deliveryId: string) => {
    setRetryingId(deliveryId);
    try {
      await api(`/api/v1/deliveries/${encodeURIComponent(deliveryId)}`, { method: "DELETE" });
      notify("Dismissed failed delivery");
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
      if (err?.status === 409) {
        void loadRef.current();
      }
    } finally {
      if (mountedRef.current) setRetryingId(null);
    }
  };

  // Uncertain deliveries may already have been posted: the operator verifies the destination
  // first, then either resends or records the delivery as already posted (optionally binding
  // the verified external message ID for update_or_create cards).
  const reconcileDelivery = async (deliveryId: string, action: "resend" | "mark_delivered") => {
    setRetryingId(deliveryId);
    try {
      const payload: Record<string, string> = { action };
      const extId = (reconcileExtIds[deliveryId] || "").trim();
      if (action === "mark_delivered" && extId) {
        payload.external_message_id = extId;
      }
      const res = await api(`/api/v1/deliveries/${encodeURIComponent(deliveryId)}/reconcile`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setOutput(JSON.stringify(res, null, 2));
      setReconcileExtIds((prev) => {
        if (!(deliveryId in prev)) return prev;
        const next = { ...prev };
        delete next[deliveryId];
        return next;
      });
      const outcome: string = res?.outcome || res?.item?.status || "";
      if (action === "mark_delivered") {
        if (extId && res?.external_message_id_bound === true) {
          notify("Marked as delivered (message ID bound)");
        } else if (extId && res?.external_message_id_bound === false) {
          notify("Marked as delivered (message ID not bound)");
        } else {
          notify("Marked as delivered");
        }
      } else if (outcome === "delivered") {
        notify("Delivery resent");
      } else if (outcome === "superseded" || outcome === "dismissed") {
        notify("Delivery already superseded by a newer update");
      } else if (outcome === "queued") {
        notify("Resend queued behind an active delivery");
      } else if (outcome === "uncertain") {
        notify(res?.error || "Delivery outcome remains uncertain", true);
      } else if (outcome === "retry_queued") {
        notify(res?.error || "Resend failed; queued for retry", true);
      } else if (res?.ok === false) {
        notify(res?.error || "Resend failed", true);
      } else {
        notify("Delivery reconciled");
      }
      void loadRef.current();
    } catch (err: any) {
      if (err?.status === 401) stopOnAuthFailure();
      notify(err.message, true);
      if (err?.status === 409) {
        void loadRef.current();
      }
    } finally {
      if (mountedRef.current) setRetryingId(null);
    }
  };

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Dashboard</h1>
          <p>{status ? `${status.name} v${status.version} • uptime ${status.uptime_seconds}s` : "Loading..."}</p>
        </div>
        <div className="row" style={{ gap: 8 }}>
          {streamStatus === "live" ? (
            <span
              className="badge b-ok"
              title="Connected to real-time server event stream (/api/v1/stream)"
            >
              <Radio size={12} /> Live
            </span>
          ) : (
            <span
              className="tag"
              title="Polling every 5 seconds while real-time stream is unavailable"
            >
              {streamStatus === "connecting" ? "Connecting..." : "Polling"}
            </span>
          )}
          <button onClick={load}><RefreshCw size={14} /> Refresh</button>
        </div>
      </div>

      {isAdmin && packsCount === 0 && onOpenPackStore && (
        <div
          className="card row-between"
          style={{ gap: 12, flexWrap: "wrap", borderColor: "var(--accent)" }}
        >
          <div>
            <div style={{ fontWeight: 600, fontSize: "0.9rem" }}>
              <Package size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
              Running Pure Core — No Bridge Packs Installed Yet
            </div>
            <div className="muted" style={{ fontSize: "0.8rem", marginTop: 2 }}>
              Universal notification connectors are ready. Browse the signed Pack Store anytime to
              add domain plugins, Studio tabs, AI skills, and client companions.
            </div>
          </div>
          <button className="primary sm" onClick={onOpenPackStore}>
            <Package size={13} /> Browse Pack Store
          </button>
        </div>
      )}

      <div className="grid-4">
        <div className="card stat-card"><div className="stat-label">Plugins</div><div className="stat-value">{status?.plugins ?? "-"}</div></div>
        <div className="card stat-card"><div className="stat-label">Data Sources</div><div className="stat-value">{status?.targets ?? "-"}</div></div>
        <div className="card stat-card"><div className="stat-label">Routes</div><div className="stat-value">{status?.routes ?? "-"}</div></div>
        <div className="card stat-card">
          <div className="stat-label">Active Timers</div>
          <div className="stat-value">{status?.timers ?? "-"}</div>
          {((status?.pending_retries ?? 0) > 0 || (status?.dead_letters ?? 0) > 0 || (status?.uncertain_deliveries ?? 0) > 0) && (
            <div className="muted" style={{ fontSize: "0.75rem", marginTop: "0.2rem" }}>
              {status?.pending_retries ?? 0} retrying · {status?.dead_letters ?? 0} dead-letter
              {(status?.uncertain_deliveries ?? 0) > 0 ? ` · ${status.uncertain_deliveries} uncertain` : ""}
            </div>
          )}
        </div>
      </div>

      {deliveriesErr && (
        <div className="warn-box" style={{ marginBottom: "0.75rem" }}>
          Delivery outbox unavailable: {deliveriesErr}
        </div>
      )}

      {deliveries.length > 0 && (
        <div className="card" style={{ borderColor: "var(--warn, #d29922)" }}>
          <div className="row-between" style={{ marginBottom: "0.5rem" }}>
            <div className="row" style={{ gap: "0.45rem" }}>
              <AlertTriangle size={16} style={{ color: "var(--warn, #d29922)" }} />
              <h2 style={{ margin: 0 }}>Delivery Retry &amp; Dead-Letter Queue ({deliveries.length})</h2>
            </div>
            <div className="row" style={{ gap: 8 }}>
              <span className="muted" style={{ fontSize: "0.82rem" }}>
                Automatic exponential backoff is active; retry immediately or dismiss resolved items.
              </span>
              {onOpenDeliveries && (
                <button className="sm" onClick={() => onOpenDeliveries("outbox")}>
                  View Outbox →
                </button>
              )}
            </div>
          </div>
          <div style={{ overflowX: "auto" }}>
            <table>
              <thead>
                <tr>
                  <th>Status</th>
                  <th>Route</th>
                  <th>Target</th>
                  <th>Attempts</th>
                  <th>Next Retry (UTC)</th>
                  <th>Last Error</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {deliveries.map((d) => {
                  const rowCanSend =
                    isAdmin || hasPerm(user, "card.send", d.campaign_id || undefined);
                  return (
                  <tr key={d.delivery_id}>
                    <td>
                      <div className="row" style={{ gap: 4 }}>
                        <span className={`badge ${d.status === "dead_letter" || d.status === "uncertain" ? "b-error" : "b-warn"}`}>
                          {d.status === "dead_letter" ? "dead-letter" : d.status === "uncertain" ? "uncertain" : "retrying"}
                        </span>
                        {d.non_retryable === true && (
                          <span
                            className="badge b-error"
                            style={{ fontSize: "0.66rem" }}
                            title="Diagnostic dead-letter; cannot be retried"
                          >
                            <ShieldAlert size={10} style={{ verticalAlign: "middle", marginRight: 2 }} />
                            non-retryable
                          </span>
                        )}
                      </div>
                    </td>
                    <td><b>{d.route_id}</b></td>
                    <td><code>{d.destination_id}</code></td>
                    <td>{d.attempts} / {d.max_attempts}</td>
                    <td className="muted">
                      {d.next_retry_at
                        ? d.next_retry_at.replace("T", " ").slice(0, 19)
                        : d.status === "uncertain"
                          ? "verify before retry"
                          : "manual only"}
                    </td>
                    <td className="muted" style={{ maxWidth: 280, overflow: "hidden", textOverflow: "ellipsis" }}>
                      {d.last_error || "-"}
                    </td>
                    <td>
                      <div className="row">
                        {d.status === "uncertain" ? (
                          <>
                            <button
                              id={`reconcile-resend-${d.delivery_id}`}
                              className="primary sm"
                              disabled={retryingId === d.delivery_id || !isAdmin}
                              title={!isAdmin ? "Requires admin" : "Verified it was NOT posted: send it again"}
                              onClick={() => reconcileDelivery(d.delivery_id, "resend")}
                            >
                              <Send size={12} /> Resend
                            </button>
                            {d.update_key && (
                              <input
                                id={`reconcile-ext-id-${d.delivery_id}`}
                                type="text"
                                value={reconcileExtIds[d.delivery_id] || ""}
                                disabled={retryingId === d.delivery_id || !isAdmin}
                                onChange={(e) =>
                                  setReconcileExtIds((prev) => ({
                                    ...prev,
                                    [d.delivery_id]: e.target.value,
                                  }))
                                }
                                placeholder="Optional message ID"
                                aria-label="Optional verified external message ID"
                                title="Optional verified external message ID to bind future PATCH updates"
                                style={{ width: 150, padding: "0.2rem 0.45rem", fontSize: "0.78rem" }}
                              />
                            )}
                            <button
                              id={`reconcile-delivered-${d.delivery_id}`}
                              className="sm"
                              disabled={retryingId === d.delivery_id || !isAdmin}
                              title={!isAdmin ? "Requires admin" : "Verified it WAS posted: record as delivered"}
                              onClick={() => reconcileDelivery(d.delivery_id, "mark_delivered")}
                            >
                              <Check size={12} /> Mark delivered
                            </button>
                          </>
                        ) : (
                          <button
                            className="primary sm"
                            disabled={retryingId === d.delivery_id || !rowCanSend || d.non_retryable === true}
                            title={
                              d.non_retryable === true
                                ? "Non-retryable diagnostic dead letter; dismiss after reviewing"
                                : !rowCanSend
                                  ? "Requires card.send permission"
                                  : "Retry delivery immediately"
                            }
                            onClick={() => retryDelivery(d.delivery_id)}
                          >
                            <RotateCcw size={12} /> {retryingId === d.delivery_id ? "Retrying..." : "Retry Now"}
                          </button>
                        )}
                        <button
                          className="sm danger"
                          disabled={retryingId === d.delivery_id || !rowCanSend}
                          title={!rowCanSend ? "Requires card.send permission" : "Dismiss failed delivery"}
                          onClick={() => dismissDelivery(d.delivery_id)}
                        >
                          <X size={12} /> Dismiss
                        </button>
                      </div>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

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
                        {canSend && (
                          <button className="primary sm" onClick={() => trigger(r.route_id, false)}><Play size={12} /> Trigger</button>
                        )}
                        <button className="sm" onClick={() => trigger(r.route_id, true)}><Eye size={12} /> Dry Run</button>
                        {canManageRoutes && (
                          <button className="sm" onClick={() => toggle(r.route_id, r.paused)}>
                            {r.paused ? <><Play size={12} /> Resume</> : <><Pause size={12} /> Pause</>}
                          </button>
                        )}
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
                    <td>
                      {isAdmin && (
                        <button className="sm" onClick={() => fireTimer(t.timer_id)}><Zap size={12} /> Fire</button>
                      )}
                    </td>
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
        <div className="row-between" style={{ marginBottom: "0.5rem" }}>
          <h2 style={{ margin: 0 }}>Recent Run History</h2>
          {onOpenDeliveries && (
            <button className="sm" onClick={() => onOpenDeliveries("history")}>
              View All History →
            </button>
          )}
        </div>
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
