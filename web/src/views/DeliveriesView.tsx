import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  History,
  Inbox,
  Radio,
  RefreshCw,
  RotateCcw,
  Send,
  ShieldAlert,
  X,
} from "lucide-react";
import { api, AuthUser, hasPerm } from "../api";
import { subscribeStudioStream, type StreamStatus } from "../sse";

export type DeliveriesTab = "outbox" | "history";

export interface OutboxCounts {
  pending: number;
  dead_letter: number;
  uncertain: number;
}

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  activeCampaignId?: string;
  initialTab?: DeliveriesTab;
  onCountsChange?: (counts: OutboxCounts) => void;
}

const OUTBOX_STATUS_PRESETS = [
  { value: "pending,dead_letter,uncertain", label: "Needs Attention" },
  { value: "all", label: "All Statuses" },
  { value: "uncertain", label: "Uncertain" },
  { value: "dead_letter", label: "Dead-Letter" },
  { value: "pending", label: "Pending / Retrying" },
  { value: "processing", label: "Processing" },
  { value: "delivered", label: "Delivered" },
  { value: "dismissed", label: "Dismissed / Superseded" },
];

const HISTORY_STATUS_OPTIONS = [
  { value: "", label: "All Statuses" },
  { value: "ok", label: "OK" },
  { value: "error", label: "Error" },
  { value: "partial", label: "Partial" },
  { value: "skipped", label: "Skipped" },
  { value: "dry_run", label: "Dry Run" },
];

function formatUtc(ts?: string | null): string {
  if (!ts) return "-";
  return String(ts).replace("T", " ").slice(0, 19);
}

function parseTargetsJson(raw: unknown): string[] {
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw.filter((v): v is string => typeof v === "string" && v.length > 0);
  }
  if (typeof raw !== "string") return [];
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.filter((v): v is string => typeof v === "string" && v.length > 0);
    }
  } catch {
    // Ignore malformed JSON
  }
  return [];
}

function extractDeliveryTargets(item: any): string[] {
  const seen = new Set<string>();
  const events = Array.isArray(item?.events) ? item.events : [];
  for (const ev of events) {
    if (!ev || typeof ev !== "object") continue;
    const prov = ev?.metadata?._provenance_targets;
    if (Array.isArray(prov)) {
      for (const t of prov) {
        if (typeof t === "string" && t.length > 0) seen.add(t);
      }
    }
    if (typeof ev?.target_id === "string" && ev.target_id.length > 0) {
      seen.add(ev.target_id);
    }
  }
  return Array.from(seen);
}

function isNonRetryable(item: any): boolean {
  if (item?.non_retryable === true) return true;
  if (item?.destination_id === "dead_letter:budget") return true;
  const msg = item?.message;
  if (msg && typeof msg === "object") {
    if (msg._non_retryable === true) return true;
    if (msg.extensions && typeof msg.extensions === "object" && msg.extensions.non_retryable === true) {
      return true;
    }
  }
  return false;
}

function statusBadgeClass(status: string): string {
  if (status === "dead_letter" || status === "uncertain" || status === "error") return "b-error";
  if (status === "delivered" || status === "ok") return "b-ok";
  if (status === "processing" || status === "dry_run") return "b-info";
  return "b-warn";
}

function statusLabel(status: string): string {
  if (status === "dead_letter") return "dead-letter";
  if (status === "pending") return "retrying";
  return status || "unknown";
}

export const DeliveriesView: React.FC<Props> = ({
  notify,
  user,
  activeCampaignId = "",
  initialTab = "outbox",
  onCountsChange,
}) => {
  const [tab, setTab] = useState<DeliveriesTab>(initialTab);
  const [deliveries, setDeliveries] = useState<any[]>([]);
  const [counts, setCounts] = useState<OutboxCounts>({ pending: 0, dead_letter: 0, uncertain: 0 });
  const [history, setHistory] = useState<any[]>([]);
  const [routeIds, setRouteIds] = useState<string[]>([]);
  const [campaigns, setCampaigns] = useState<{ campaign_id: string; name?: string }[]>([]);
  const [outboxErr, setOutboxErr] = useState<string>("");
  const [historyErr, setHistoryErr] = useState<string>("");
  const [conflictBanner, setConflictBanner] = useState<string>("");

  // Filters
  const [statusFilter, setStatusFilter] = useState<string>("pending,dead_letter,uncertain");
  const [routeFilter, setRouteFilter] = useState<string>("");
  const [campaignFilter, setCampaignFilter] = useState<string>(activeCampaignId);
  const [destinationFilter, setDestinationFilter] = useState<string>("");
  const [historyStatusFilter, setHistoryStatusFilter] = useState<string>("");
  const [limit, setLimit] = useState<number>(50);

  // Interaction state
  const [expandedDeliveryId, setExpandedDeliveryId] = useState<string | null>(null);
  const [expandedRunId, setExpandedRunId] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [reconcileExtIds, setReconcileExtIds] = useState<Record<string, string>>({});
  const [streamStatus, setStreamStatus] = useState<StreamStatus>("connecting");

  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const refreshDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const destDebounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const unsubscribeRef = useRef<(() => void) | null>(null);
  const hasConnectedOnceRef = useRef(false);
  const authStoppedRef = useRef(false);
  const mountedRef = useRef(true);
  const outboxGenRef = useRef(0);
  const historyGenRef = useRef(0);

  const [debouncedDestinationFilter, setDebouncedDestinationFilter] = useState<string>("");

  const isAdmin = !user || user.role === "admin";

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    setCampaignFilter(activeCampaignId);
  }, [activeCampaignId]);

  useEffect(() => {
    if (destDebounceRef.current) {
      clearTimeout(destDebounceRef.current);
      destDebounceRef.current = null;
    }
    const trimmed = destinationFilter.trim();
    if (!trimmed) {
      setDebouncedDestinationFilter("");
      return;
    }
    destDebounceRef.current = setTimeout(() => {
      destDebounceRef.current = null;
      if (mountedRef.current) setDebouncedDestinationFilter(trimmed);
    }, 250);
    return () => {
      if (destDebounceRef.current) {
        clearTimeout(destDebounceRef.current);
        destDebounceRef.current = null;
      }
    };
  }, [destinationFilter]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      outboxGenRef.current += 1;
      historyGenRef.current += 1;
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

  const buildDeliveriesUrl = () => {
    const params = new URLSearchParams();
    params.set("status", statusFilter);
    params.set("limit", String(limit));
    if (routeFilter) params.set("route_id", routeFilter);
    if (campaignFilter) params.set("campaign_id", campaignFilter);
    if (debouncedDestinationFilter) params.set("destination_id", debouncedDestinationFilter);
    return `/api/v1/deliveries?${params.toString()}`;
  };

  const buildHistoryUrl = () => {
    const params = new URLSearchParams();
    params.set("limit", String(limit));
    if (routeFilter) params.set("route_id", routeFilter);
    if (campaignFilter) params.set("campaign_id", campaignFilter);
    if (historyStatusFilter) params.set("status", historyStatusFilter);
    return `/api/v1/history?${params.toString()}`;
  };

  const loadMeta = async () => {
    if (authStoppedRef.current) return;
    try {
      const [rtRes, campRes] = await Promise.all([
        api("/api/v1/routes").catch(() => ({ routes: [] })),
        api("/api/v1/campaigns").catch(() => ({ campaigns: [] })),
      ]);
      if (!mountedRef.current) return;
      const ids = Array.isArray(rtRes.routes)
        ? rtRes.routes.map((r: any) => String(r.route_id)).filter(Boolean)
        : [];
      setRouteIds(ids);
      setCampaigns(Array.isArray(campRes.campaigns) ? campRes.campaigns : []);
    } catch {
      // Non-fatal metadata load
    }
  };

  const loadOutbox = async () => {
    if (authStoppedRef.current || !mountedRef.current) return;
    const gen = ++outboxGenRef.current;
    try {
      const res = await api(buildDeliveriesUrl());
      if (!mountedRef.current || outboxGenRef.current !== gen) return;
      setDeliveries(Array.isArray(res.deliveries) ? res.deliveries : []);
      const nextCounts: OutboxCounts = {
        pending: Number(res.counts?.pending ?? 0),
        dead_letter: Number(res.counts?.dead_letter ?? 0),
        uncertain: Number(res.counts?.uncertain ?? 0),
      };
      setCounts(nextCounts);
      onCountsChange?.(nextCounts);
      setOutboxErr("");
    } catch (err: any) {
      if (!mountedRef.current || outboxGenRef.current !== gen) return;
      if (err?.status === 401) stopOnAuthFailure();
      setDeliveries([]);
      setOutboxErr(err?.message || "Failed to load delivery outbox");
    }
  };

  const loadHistory = async () => {
    if (authStoppedRef.current || !mountedRef.current) return;
    const gen = ++historyGenRef.current;
    try {
      const res = await api(buildHistoryUrl());
      if (!mountedRef.current || historyGenRef.current !== gen) return;
      setHistory(Array.isArray(res.history) ? res.history : []);
      setHistoryErr("");
    } catch (err: any) {
      if (!mountedRef.current || historyGenRef.current !== gen) return;
      if (err?.status === 401) stopOnAuthFailure();
      setHistory([]);
      setHistoryErr(err?.message || "Failed to load run history");
    }
  };

  const loadData = async () => {
    await Promise.all([loadOutbox(), loadHistory()]);
  };

  const loadDataRef = useRef(loadData);
  loadDataRef.current = loadData;

  const scheduleLiveRefresh = () => {
    if (authStoppedRef.current || refreshDebounceRef.current) return;
    refreshDebounceRef.current = setTimeout(() => {
      refreshDebounceRef.current = null;
      if (!authStoppedRef.current && mountedRef.current) void loadDataRef.current();
    }, 250);
  };

  useEffect(() => {
    void loadMeta();
  }, []);

  useEffect(() => {
    void loadOutbox();
  }, [statusFilter, routeFilter, campaignFilter, debouncedDestinationFilter, limit]);

  useEffect(() => {
    void loadHistory();
  }, [routeFilter, campaignFilter, historyStatusFilter, limit]);

  useEffect(() => {
    const unsubscribe = subscribeStudioStream({
      onStatusChange: (next) => setStreamStatus(next),
      onConnected: () => {
        if (hasConnectedOnceRef.current) {
          scheduleLiveRefresh();
        }
        hasConnectedOnceRef.current = true;
      },
      onRefresh: (payload) => {
        const areas = payload?.areas;
        if (
          !Array.isArray(areas) ||
          areas.length === 0 ||
          areas.some((a) => a === "deliveries" || a === "history" || a === "status")
        ) {
          scheduleLiveRefresh();
        }
      },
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
    const intervalMs = streamStatus === "live" ? 30000 : 5000;
    pollTimerRef.current = setInterval(() => {
      if (!authStoppedRef.current) void loadDataRef.current();
    }, intervalMs);
    return () => {
      if (pollTimerRef.current) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [streamStatus]);

  const handleActionError = (err: any, action: string) => {
    if (err?.status === 401) {
      stopOnAuthFailure();
    }
    if (err?.status === 409) {
      const msg =
        err?.message ||
        `Delivery changed concurrently before ${action} completed. List refreshed.`;
      setConflictBanner(msg);
      notify(msg, true);
      void loadDataRef.current();
      return;
    }
    if (err?.status === 400) {
      notify(err?.message || `Action rejected (${action})`, true);
      void loadDataRef.current();
      return;
    }
    notify(err?.message || `Failed to ${action} delivery`, true);
  };

  const retryDelivery = async (deliveryId: string) => {
    setBusyId(deliveryId);
    setConflictBanner("");
    try {
      const res = await api(`/api/v1/deliveries/${encodeURIComponent(deliveryId)}/retry`, {
        method: "POST",
      });
      if (res.ok) {
        notify("Delivery retry succeeded");
      } else {
        notify(`Retry failed: ${res.receipt?.error || res.error || "still failing"}`, true);
      }
      void loadDataRef.current();
    } catch (err: any) {
      handleActionError(err, "retry");
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  const dismissDelivery = async (deliveryId: string) => {
    setBusyId(deliveryId);
    setConflictBanner("");
    try {
      await api(`/api/v1/deliveries/${encodeURIComponent(deliveryId)}`, { method: "DELETE" });
      notify("Delivery dismissed");
      if (expandedDeliveryId === deliveryId) setExpandedDeliveryId(null);
      void loadDataRef.current();
    } catch (err: any) {
      handleActionError(err, "dismiss");
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  const reconcileDelivery = async (deliveryId: string, action: "resend" | "mark_delivered") => {
    setBusyId(deliveryId);
    setConflictBanner("");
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
      setReconcileExtIds((prev) => {
        if (!(deliveryId in prev)) return prev;
        const next = { ...prev };
        delete next[deliveryId];
        return next;
      });
      const outcome: string = res?.outcome || res?.item?.status || "";
      if (action === "mark_delivered") {
        notify(
          extId && res?.external_message_id_bound === true
            ? "Marked as delivered (message ID bound)"
            : extId && res?.external_message_id_bound === false
              ? "Marked as delivered (message ID not bound)"
              : "Marked as delivered",
        );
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
      void loadDataRef.current();
    } catch (err: any) {
      handleActionError(err, "reconcile");
    } finally {
      if (mountedRef.current) setBusyId(null);
    }
  };

  const knownDestinations = useMemo(() => {
    const s = new Set<string>();
    for (const d of deliveries) {
      if (d?.destination_id) s.add(String(d.destination_id));
    }
    return Array.from(s).sort();
  }, [deliveries]);

  const jumpToStatus = (nextStatus: string) => {
    setStatusFilter(nextStatus);
    setTab("outbox");
  };

  const clearFilters = () => {
    setStatusFilter("pending,dead_letter,uncertain");
    setRouteFilter("");
    setCampaignFilter("");
    setDestinationFilter("");
    setHistoryStatusFilter("");
    setLimit(50);
  };

  const hasActiveFilters =
    statusFilter !== "pending,dead_letter,uncertain" ||
    Boolean(routeFilter) ||
    Boolean(campaignFilter) ||
    Boolean(destinationFilter) ||
    Boolean(historyStatusFilter) ||
    limit !== 50;

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Deliveries &amp; History</h1>
          <p>
            Inspect the durable outbound outbox, resolve uncertain or dead-letter items, and audit
            route run provenance.
          </p>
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
          <button
            onClick={() => {
              setConflictBanner("");
              void loadDataRef.current();
            }}
          >
            <RefreshCw size={14} /> Refresh
          </button>
        </div>
      </div>

      <div className="grid-4">
        <div
          className="card stat-card"
          role="button"
          tabIndex={0}
          style={{
            cursor: "pointer",
            borderColor: counts.uncertain > 0 ? "var(--err)" : undefined,
          }}
          onClick={() => jumpToStatus("uncertain")}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              jumpToStatus("uncertain");
            }
          }}
          title="Filter outbox to uncertain deliveries"
        >
          <div className="stat-label">Uncertain</div>
          <div
            className="stat-value"
            style={{ color: counts.uncertain > 0 ? "var(--err)" : undefined }}
          >
            {counts.uncertain}
          </div>
          <div className="muted" style={{ fontSize: "0.73rem" }}>
            Verify before resend
          </div>
        </div>
        <div
          className="card stat-card"
          role="button"
          tabIndex={0}
          style={{
            cursor: "pointer",
            borderColor: counts.dead_letter > 0 ? "var(--err)" : undefined,
          }}
          onClick={() => jumpToStatus("dead_letter")}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              jumpToStatus("dead_letter");
            }
          }}
          title="Filter outbox to dead-letter deliveries"
        >
          <div className="stat-label">Dead-Letter</div>
          <div
            className="stat-value"
            style={{ color: counts.dead_letter > 0 ? "var(--err)" : undefined }}
          >
            {counts.dead_letter}
          </div>
          <div className="muted" style={{ fontSize: "0.73rem" }}>
            Exhausted or non-retryable
          </div>
        </div>
        <div
          className="card stat-card"
          role="button"
          tabIndex={0}
          style={{
            cursor: "pointer",
            borderColor: counts.pending > 0 ? "var(--warn)" : undefined,
          }}
          onClick={() => jumpToStatus("pending")}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              jumpToStatus("pending");
            }
          }}
          title="Filter outbox to retrying deliveries"
        >
          <div className="stat-label">Retrying</div>
          <div
            className="stat-value"
            style={{ color: counts.pending > 0 ? "var(--warn)" : undefined }}
          >
            {counts.pending}
          </div>
          <div className="muted" style={{ fontSize: "0.73rem" }}>
            Backoff queue active
          </div>
        </div>
        <div
          className="card stat-card"
          role="button"
          tabIndex={0}
          style={{ cursor: "pointer" }}
          onClick={() => setTab("history")}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              setTab("history");
            }
          }}
          title="Open run history tab"
        >
          <div className="stat-label">Runs Shown</div>
          <div className="stat-value">{history.length}</div>
          <div className="muted" style={{ fontSize: "0.73rem" }}>
            {history.filter((h) => h.status === "error").length} error(s) in view
          </div>
        </div>
      </div>

      {conflictBanner && (
        <div
          className="warn-box row-between"
          role="alert"
          style={{ borderColor: "var(--err)", color: "var(--err)" }}
        >
          <span className="row" style={{ gap: 6 }}>
            <AlertTriangle size={14} /> {conflictBanner}
          </span>
          <button className="sm" onClick={() => setConflictBanner("")} aria-label="Dismiss warning">
            <X size={12} />
          </button>
        </div>
      )}

      <div className="tabs" role="tablist">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "outbox"}
          className={`tab ${tab === "outbox" ? "active" : ""}`}
          onClick={() => setTab("outbox")}
        >
          <Inbox size={14} /> Delivery Outbox ({deliveries.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "history"}
          className={`tab ${tab === "history" ? "active" : ""}`}
          onClick={() => setTab("history")}
        >
          <History size={14} /> Run History ({history.length})
        </button>
      </div>

      <div className="card" style={{ padding: "0.75rem 0.95rem" }}>
        <div className="row" style={{ gap: "0.65rem", alignItems: "flex-end" }}>
          {tab === "outbox" ? (
            <label className="field" style={{ minWidth: 185, marginBottom: 0 }}>
              <span>Outbox Status</span>
              <select
                aria-label="Outbox Status"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                {OUTBOX_STATUS_PRESETS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <label className="field" style={{ minWidth: 155, marginBottom: 0 }}>
              <span>Run Status</span>
              <select
                aria-label="Run Status"
                value={historyStatusFilter}
                onChange={(e) => setHistoryStatusFilter(e.target.value)}
              >
                {HISTORY_STATUS_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>
          )}

          <label className="field" style={{ minWidth: 165, marginBottom: 0 }}>
            <span>Route</span>
            <select
              aria-label="Route Filter"
              value={routeFilter}
              onChange={(e) => setRouteFilter(e.target.value)}
            >
              <option value="">All Routes</option>
              {routeIds.map((rid) => (
                <option key={rid} value={rid}>
                  {rid}
                </option>
              ))}
            </select>
          </label>

          <label className="field" style={{ minWidth: 165, marginBottom: 0 }}>
            <span>Campaign</span>
            <select
              aria-label="Campaign Filter"
              value={campaignFilter}
              onChange={(e) => setCampaignFilter(e.target.value)}
            >
              <option value="">All Campaigns</option>
              {campaigns.map((c) => (
                <option key={c.campaign_id} value={c.campaign_id}>
                  {c.name || c.campaign_id}
                </option>
              ))}
            </select>
          </label>

          {tab === "outbox" && (
            <label className="field" style={{ minWidth: 165, marginBottom: 0 }}>
              <span>Destination</span>
              <input
                aria-label="Destination Filter"
                list="outbox-destinations-list"
                value={destinationFilter}
                onChange={(e) => setDestinationFilter(e.target.value)}
                placeholder="Any destination"
              />
              <datalist id="outbox-destinations-list">
                {knownDestinations.map((dest) => (
                  <option key={dest} value={dest} />
                ))}
              </datalist>
            </label>
          )}

          <label className="field" style={{ width: 96, marginBottom: 0 }}>
            <span>Limit</span>
            <select
              aria-label="Limit"
              value={limit}
              onChange={(e) => setLimit(Number(e.target.value))}
            >
              <option value={25}>25</option>
              <option value={50}>50</option>
              <option value={100}>100</option>
              <option value={200}>200</option>
            </select>
          </label>

          {hasActiveFilters && (
            <button className="sm" onClick={clearFilters} style={{ marginBottom: 2 }}>
              <X size={12} /> Clear
            </button>
          )}
        </div>
      </div>

      {tab === "outbox" && (
        <div className="card">
          {outboxErr && <div className="warn-box">Delivery outbox unavailable: {outboxErr}</div>}
          {deliveries.length === 0 ? (
            <p className="muted" style={{ margin: 0 }}>
              {outboxErr
                ? "Unable to display deliveries."
                : statusFilter === "pending,dead_letter,uncertain"
                  ? "No deliveries currently need attention."
                  : "No deliveries match the current filters."}
            </p>
          ) : (
            <div style={{ overflowX: "auto" }}>
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 28 }}></th>
                    <th>Status</th>
                    <th>Route / Campaign</th>
                    <th>Destination</th>
                    <th>Attempts</th>
                    <th>Next Retry / Updated (UTC)</th>
                    <th>Last Error</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {deliveries.map((d) => {
                    const expanded = expandedDeliveryId === d.delivery_id;
                    const nonRetryable = isNonRetryable(d);
                    const provTargets = extractDeliveryTargets(d);
                    const rowCanSend =
                      isAdmin || hasPerm(user, "card.send", d.campaign_id || undefined);
                    const actionable =
                      d.status === "pending" ||
                      d.status === "dead_letter" ||
                      d.status === "uncertain";
                    return (
                      <React.Fragment key={d.delivery_id}>
                        <tr
                          className={`data-row ${expanded ? "expanded" : ""}`}
                          onClick={() =>
                            setExpandedDeliveryId(expanded ? null : d.delivery_id)
                          }
                          style={{ cursor: "pointer" }}
                        >
                          <td onClick={(e) => e.stopPropagation()}>
                            <button
                              type="button"
                              aria-expanded={expanded}
                              aria-label={
                                expanded ? "Collapse delivery details" : "Expand delivery details"
                              }
                              onClick={() =>
                                setExpandedDeliveryId(expanded ? null : d.delivery_id)
                              }
                              style={{
                                background: "none",
                                border: "none",
                                padding: 2,
                                cursor: "pointer",
                                display: "inline-flex",
                                alignItems: "center",
                              }}
                            >
                              {expanded ? (
                                <ChevronDown size={14} className="muted" />
                              ) : (
                                <ChevronRight size={14} className="muted" />
                              )}
                            </button>
                          </td>
                          <td>
                            <div className="row" style={{ gap: 4 }}>
                              <span className={`badge ${statusBadgeClass(d.status)}`}>
                                {statusLabel(d.status)}
                              </span>
                              {nonRetryable && (
                                <span
                                  className="badge b-error"
                                  title="Diagnostic dead-letter (e.g., template budget exceeded); cannot be retried"
                                  style={{ fontSize: "0.66rem" }}
                                >
                                  <ShieldAlert
                                    size={10}
                                    style={{ verticalAlign: "middle", marginRight: 2 }}
                                  />
                                  non-retryable
                                </span>
                              )}
                            </div>
                          </td>
                          <td>
                            <b>{d.route_id}</b>
                            {d.campaign_id && (
                              <div className="muted" style={{ fontSize: "0.73rem" }}>
                                {d.campaign_id}
                              </div>
                            )}
                          </td>
                          <td>
                            <code>{d.destination_id}</code>
                          </td>
                          <td>
                            {d.attempts} / {d.max_attempts}
                          </td>
                          <td className="muted" style={{ whiteSpace: "nowrap" }}>
                            {d.next_retry_at ? (
                              <span>
                                <Clock
                                  size={11}
                                  style={{ verticalAlign: "middle", marginRight: 3 }}
                                />
                                {formatUtc(d.next_retry_at)}
                              </span>
                            ) : d.status === "uncertain" ? (
                              "verify before retry"
                            ) : nonRetryable ? (
                              "dismiss only"
                            ) : (
                              formatUtc(d.updated_at)
                            )}
                          </td>
                          <td
                            className="muted"
                            style={{
                              maxWidth: 260,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                            title={d.last_error || undefined}
                          >
                            {d.last_error || "-"}
                          </td>
                          <td onClick={(e) => e.stopPropagation()}>
                            {actionable ? (
                              <div className="row" style={{ gap: 4 }}>
                                {d.status === "uncertain" ? (
                                  <>
                                    <button
                                      id={`outbox-resend-${d.delivery_id}`}
                                      className="primary sm"
                                      disabled={busyId === d.delivery_id || !isAdmin}
                                      title={
                                        !isAdmin
                                          ? "Requires admin"
                                          : "Verified it was NOT posted: send it again"
                                      }
                                      onClick={() => reconcileDelivery(d.delivery_id, "resend")}
                                    >
                                      <Send size={12} /> Resend
                                    </button>
                                    {d.update_key && (
                                      <input
                                        id={`outbox-ext-id-${d.delivery_id}`}
                                        type="text"
                                        value={reconcileExtIds[d.delivery_id] || ""}
                                        disabled={busyId === d.delivery_id || !isAdmin}
                                        onChange={(e) =>
                                          setReconcileExtIds((prev) => ({
                                            ...prev,
                                            [d.delivery_id]: e.target.value,
                                          }))
                                        }
                                        placeholder="Message ID"
                                        aria-label="Optional verified external message ID"
                                        style={{
                                          width: 120,
                                          padding: "0.2rem 0.4rem",
                                          fontSize: "0.75rem",
                                        }}
                                      />
                                    )}
                                    <button
                                      id={`outbox-delivered-${d.delivery_id}`}
                                      className="sm"
                                      disabled={busyId === d.delivery_id || !isAdmin}
                                      title={
                                        !isAdmin
                                          ? "Requires admin"
                                          : "Verified it WAS posted: record as delivered"
                                      }
                                      onClick={() =>
                                        reconcileDelivery(d.delivery_id, "mark_delivered")
                                      }
                                    >
                                      <Check size={12} /> Mark delivered
                                    </button>
                                  </>
                                ) : (
                                  <button
                                    id={`outbox-retry-${d.delivery_id}`}
                                    className="primary sm"
                                    disabled={
                                      busyId === d.delivery_id || !rowCanSend || nonRetryable
                                    }
                                    title={
                                      nonRetryable
                                        ? "Non-retryable diagnostic dead letter; dismiss after reviewing"
                                        : !rowCanSend
                                          ? "Requires card.send permission"
                                          : "Retry delivery immediately"
                                    }
                                    onClick={() => retryDelivery(d.delivery_id)}
                                  >
                                    <RotateCcw size={12} />{" "}
                                    {busyId === d.delivery_id ? "Retrying..." : "Retry Now"}
                                  </button>
                                )}
                                <button
                                  id={`outbox-dismiss-${d.delivery_id}`}
                                  className="sm danger"
                                  disabled={busyId === d.delivery_id || !rowCanSend}
                                  title={
                                    !rowCanSend
                                      ? "Requires card.send permission"
                                      : "Dismiss delivery"
                                  }
                                  onClick={() => dismissDelivery(d.delivery_id)}
                                >
                                  <X size={12} /> Dismiss
                                </button>
                              </div>
                            ) : (
                              <span className="muted" style={{ fontSize: "0.75rem" }}>
                                —
                              </span>
                            )}
                          </td>
                        </tr>
                        {expanded && (
                          <tr className="data-row expanded">
                            <td colSpan={8} style={{ padding: "0.75rem 1rem" }}>
                              <div className="grid-2" style={{ marginBottom: "0.6rem" }}>
                                <div>
                                  <div
                                    className="muted"
                                    style={{ fontSize: "0.74rem", marginBottom: 4 }}
                                  >
                                    <b>Delivery Metadata</b>
                                  </div>
                                  <div
                                    style={{
                                      display: "grid",
                                      gridTemplateColumns: "140px 1fr",
                                      gap: "0.2rem 0.5rem",
                                      fontSize: "0.78rem",
                                    }}
                                  >
                                    <span className="muted">Delivery ID</span>
                                    <code>{d.delivery_id}</code>
                                    <span className="muted">Campaign</span>
                                    <span>{d.campaign_id || "—"}</span>
                                    <span className="muted">Seq / Lease Gen</span>
                                    <code>
                                      seq={d.seq ?? 0} · lease_gen={d.lease_generation ?? 0}
                                    </code>
                                    <span className="muted">Update Key</span>
                                    <code>{d.update_key || "—"}</code>
                                    <span className="muted">Idempotency Key</span>
                                    <code>{d.idempotency_key || "—"}</code>
                                    <span className="muted">Created (UTC)</span>
                                    <span>{formatUtc(d.created_at)}</span>
                                    <span className="muted">Updated (UTC)</span>
                                    <span>{formatUtc(d.updated_at)}</span>
                                    <span className="muted">Provenance Targets</span>
                                    <span className="row" style={{ gap: 4 }}>
                                      {provTargets.length > 0 ? (
                                        provTargets.map((t) => (
                                          <span key={t} className="tag">
                                            {t}
                                          </span>
                                        ))
                                      ) : (
                                        <span className="muted">—</span>
                                      )}
                                    </span>
                                  </div>
                                  {d.last_error && (
                                    <div style={{ marginTop: "0.6rem" }}>
                                      <div
                                        className="muted"
                                        style={{ fontSize: "0.74rem", marginBottom: 2 }}
                                      >
                                        <b>Full Error</b>
                                      </div>
                                      <pre className="code-box" style={{ maxHeight: 120 }}>
                                        {d.last_error}
                                      </pre>
                                    </div>
                                  )}
                                </div>
                                <div>
                                  <div
                                    className="muted"
                                    style={{ fontSize: "0.74rem", marginBottom: 4 }}
                                  >
                                    <b>
                                      Message Payload ({Array.isArray(d.events) ? d.events.length : 0}{" "}
                                      event{Array.isArray(d.events) && d.events.length === 1 ? "" : "s"})
                                    </b>
                                  </div>
                                  <pre className="code-box" style={{ maxHeight: 220 }}>
                                    {JSON.stringify(d.message ?? {}, null, 2)}
                                  </pre>
                                </div>
                              </div>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === "history" && (
        <div className="card">
          {historyErr && <div className="warn-box">Run history unavailable: {historyErr}</div>}
          {history.length === 0 ? (
            <p className="muted" style={{ margin: 0 }}>
              {historyErr
                ? "Unable to display run history."
                : "No runs match the current filters."}
            </p>
          ) : (
            <div style={{ overflowX: "auto" }}>
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 28 }}></th>
                    <th>Time (UTC)</th>
                    <th>Route</th>
                    <th>Campaign</th>
                    <th>Targets (Provenance)</th>
                    <th>Trigger</th>
                    <th>Status</th>
                    <th>In / Out</th>
                    <th>Duration</th>
                    <th>Error</th>
                  </tr>
                </thead>
                <tbody>
                  {history.map((h) => {
                    const expanded = expandedRunId === h.run_id;
                    const targets = parseTargetsJson(h.targets_json);
                    return (
                      <React.Fragment key={h.run_id}>
                        <tr
                          className={`data-row ${expanded ? "expanded" : ""}`}
                          onClick={() => setExpandedRunId(expanded ? null : h.run_id)}
                          style={{ cursor: "pointer" }}
                        >
                          <td onClick={(e) => e.stopPropagation()}>
                            <button
                              type="button"
                              aria-expanded={expanded}
                              aria-label={expanded ? "Collapse run details" : "Expand run details"}
                              onClick={() => setExpandedRunId(expanded ? null : h.run_id)}
                              style={{
                                background: "none",
                                border: "none",
                                padding: 2,
                                cursor: "pointer",
                                display: "inline-flex",
                                alignItems: "center",
                              }}
                            >
                              {expanded ? (
                                <ChevronDown size={14} className="muted" />
                              ) : (
                                <ChevronRight size={14} className="muted" />
                              )}
                            </button>
                          </td>
                          <td style={{ whiteSpace: "nowrap" }}>{formatUtc(h.created_at)}</td>
                          <td>
                            <b>{h.route_id}</b>
                          </td>
                          <td className="muted">{h.campaign_id || "—"}</td>
                          <td>
                            {targets.length > 0 ? (
                              <div className="row" style={{ gap: 3 }}>
                                {targets.map((t) => (
                                  <span key={t} className="tag">
                                    {t}
                                  </span>
                                ))}
                              </div>
                            ) : (
                              <span
                                className="muted"
                                title="No target provenance recorded on this run"
                              >
                                —
                              </span>
                            )}
                          </td>
                          <td>{h.trigger_mode}</td>
                          <td>
                            <span className={`badge ${statusBadgeClass(h.status)}`}>
                              {h.status}
                            </span>
                          </td>
                          <td>
                            {h.events_in} / {h.messages_out}
                          </td>
                          <td style={{ whiteSpace: "nowrap" }}>
                            {Number(h.duration_ms || 0).toFixed(1)} ms
                          </td>
                          <td
                            className="muted"
                            style={{
                              maxWidth: 240,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                            title={h.error || undefined}
                          >
                            {h.error || "-"}
                          </td>
                        </tr>
                        {expanded && (
                          <tr className="data-row expanded">
                            <td colSpan={10} style={{ padding: "0.7rem 1rem" }}>
                              <div
                                style={{
                                  display: "grid",
                                  gridTemplateColumns: "140px 1fr",
                                  gap: "0.25rem 0.6rem",
                                  fontSize: "0.78rem",
                                }}
                              >
                                <span className="muted">Run ID</span>
                                <code>{h.run_id}</code>
                                <span className="muted">Triggered By</span>
                                <span>{h.triggered_by || "—"}</span>
                                <span className="muted">Campaign</span>
                                <span>{h.campaign_id || "—"}</span>
                                <span className="muted">Targets</span>
                                <span className="row" style={{ gap: 4 }}>
                                  {targets.length > 0 ? (
                                    targets.map((t) => (
                                      <span key={t} className="tag">
                                        {t}
                                      </span>
                                    ))
                                  ) : (
                                    <span className="muted">None recorded</span>
                                  )}
                                </span>
                              </div>
                              {h.error && (
                                <div style={{ marginTop: "0.55rem" }}>
                                  <div
                                    className="muted"
                                    style={{ fontSize: "0.74rem", marginBottom: 2 }}
                                  >
                                    <b>Full Error</b>
                                  </div>
                                  <pre className="code-box" style={{ maxHeight: 160 }}>
                                    {h.error}
                                  </pre>
                                </div>
                              )}
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
