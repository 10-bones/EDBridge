import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FlaskConical,
  Image as ImageIcon,
  Play,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { api, AuthUser, hasPerm } from "../api";
import { RawDataExplorer } from "./RawDataExplorer";

export interface SimEventInput {
  event: any;
  label: string;
}

export interface RouteSimulatorPanelProps {
  routeId: string;
  draft: any;
  savedRoute?: any;
  catalog: any;
  user?: AuthUser | null;
  activeCampaignId?: string;
  notify: (msg: string, isErr?: boolean) => void;
  initialSimEvent?: SimEventInput | null;
  onConsumeSimEvent?: () => void;
}

interface SampleOption {
  key: string;
  group: "live" | "plugin";
  label: string;
  event: any;
}

function safeExternalUrl(raw?: string | null): string | null {
  if (!raw || typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.href;
    }
  } catch {
    return null;
  }
  return null;
}

function colorIntToHex(color?: number | null): string {
  if (typeof color !== "number" || !Number.isFinite(color)) return "var(--info)";
  const clamped = Math.max(0, Math.min(0xffffff, Math.round(color)));
  return `#${clamped.toString(16).padStart(6, "0")}`;
}

/**
 * Strip inline <img> elements from rendered HTML preview unless the operator
 * explicitly enables external media loading (prevents unsolicited network requests).
 */
function stripInlineImages(htmlStr: string): string {
  if (!htmlStr) return "";
  return htmlStr.replace(
    /<img\b[^>]*>/gi,
    '<span class="tag">[external image hidden in dry-run preview]</span>',
  );
}

function deriveRouteDefaults(routeObj: any): {
  triggerMode: "event_driven" | "timed" | "manual";
  applyFilters: boolean;
} {
  const mode = routeObj?.mode;
  if (mode === "timed") {
    return {
      triggerMode: "timed",
      applyFilters: routeObj?.action !== "poll",
    };
  }
  if (mode === "manual") {
    return { triggerMode: "manual", applyFilters: false };
  }
  return { triggerMode: "event_driven", applyFilters: true };
}

export const RouteSimulatorPanel: React.FC<RouteSimulatorPanelProps> = ({
  routeId,
  draft,
  savedRoute,
  catalog,
  user,
  activeCampaignId,
  notify,
  initialSimEvent,
  onConsumeSimEvent,
}) => {
  const [liveSamples, setLiveSamples] = useState<Record<string, any[]>>({});
  const [selectedKey, setSelectedKey] = useState<string>("");
  const [loadedFromLabel, setLoadedFromLabel] = useState<string>(() =>
    initialSimEvent?.event
      ? initialSimEvent.label || initialSimEvent.event.event_type || "Event"
      : "",
  );
  const [eventJson, setEventJson] = useState<string>(() =>
    initialSimEvent?.event ? JSON.stringify(initialSimEvent.event, null, 2) : "",
  );
  const [jsonError, setJsonError] = useState<string>("");

  const canSimulateDraft =
    user?.role === "admin" ||
    (Boolean(draft?.campaign_id) &&
      hasPerm(user, "route.manage", draft.campaign_id) &&
      hasPerm(user, "campaign.view", draft.campaign_id));
  const canSimulateSaved = Boolean(savedRoute);

  const [routeSource, setRouteSource] = useState<"draft" | "saved">(() =>
    !canSimulateDraft && canSimulateSaved ? "saved" : "draft",
  );
  const activeRouteObj = routeSource === "saved" && savedRoute ? savedRoute : draft;
  const effectiveCampaignId: string | null =
    activeRouteObj?.campaign_id || (routeSource === "saved" ? activeCampaignId || null : null);
  const canRunLiveEnrichers =
    user?.role === "admin" ||
    (Boolean(effectiveCampaignId) &&
      (hasPerm(user, "data.poll", effectiveCampaignId) ||
        hasPerm(user, "card.edit", effectiveCampaignId) ||
        hasPerm(user, "card.create", effectiveCampaignId)));

  const initialDefaults = deriveRouteDefaults(activeRouteObj);
  const [triggerMode, setTriggerMode] = useState<"event_driven" | "timed" | "manual">(
    initialDefaults.triggerMode,
  );
  const [applyFilters, setApplyFilters] = useState<boolean>(initialDefaults.applyFilters);
  const [runEnrichers, setRunEnrichers] = useState<boolean>(false);
  const [allowExternalMedia, setAllowExternalMedia] = useState<boolean>(false);

  const [running, setRunning] = useState<boolean>(false);
  const [result, setResult] = useState<any>(null);
  const [simError, setSimError] = useState<string>("");
  const [previewTab, setPreviewTab] = useState<"card" | "plain" | "json">("card");
  const [previewIdx, setPreviewIdx] = useState<number>(0);
  const [showEnriched, setShowEnriched] = useState<boolean>(false);
  const [enrichedIdx, setEnrichedIdx] = useState<number>(0);

  const runSeqRef = useRef<number>(0);
  const abortRef = useRef<AbortController | null>(null);
  const unmountedRef = useRef<boolean>(false);
  const hasSeededRef = useRef<boolean>(Boolean(initialSimEvent?.event));
  const prevRouteIdRef = useRef<string>(routeId);
  const prevUserIdRef = useRef<string>(user?.user_id || "");

  const cancelInFlightAndClear = (clearResult = true) => {
    runSeqRef.current += 1;
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    setRunning(false);
    if (clearResult) {
      setResult(null);
      setSimError("");
      setAllowExternalMedia(false);
    }
  };

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null;
      }
    };
  }, []);

  // Reset all session-bound replay state if authenticated identity changes without unmount
  const currentUserId = user?.user_id || "";
  useEffect(() => {
    if (prevUserIdRef.current === currentUserId) return;
    prevUserIdRef.current = currentUserId;
    cancelInFlightAndClear(true);
    hasSeededRef.current = false;
    setLiveSamples({});
    setSelectedKey("");
    setLoadedFromLabel("");
    setEventJson("");
    setJsonError("");
    setRunEnrichers(false);
    setAllowExternalMedia(false);
  }, [currentUserId]);

  // Keep routeSource valid when switching routes or permissions
  useEffect(() => {
    if (routeSource === "saved" && !canSimulateSaved) {
      setRouteSource("draft");
    } else if (routeSource === "draft" && !canSimulateDraft && canSimulateSaved) {
      setRouteSource("saved");
    }
  }, [canSimulateSaved, canSimulateDraft, routeSource]);

  // Reset live enricher opt-in if permission is lost
  useEffect(() => {
    if (runEnrichers && !canRunLiveEnrichers) {
      setRunEnrichers(false);
    }
  }, [runEnrichers, canRunLiveEnrichers]);

  // Reset explicit live-enricher consent whenever route, source, campaign, or enrichers change
  const effectiveEnrichersKey = useMemo(
    () =>
      JSON.stringify(
        Array.isArray(activeRouteObj?.enrichers)
          ? activeRouteObj.enrichers.map((e: any) => String(e))
          : [],
      ),
    [activeRouteObj?.enrichers],
  );
  const consentScopeKey = `${routeId}|${routeSource}|${activeCampaignId || ""}|${effectiveCampaignId || ""}|${effectiveEnrichersKey}`;
  const prevConsentScopeRef = useRef<string>(consentScopeKey);
  useEffect(() => {
    if (prevConsentScopeRef.current === consentScopeKey) return;
    prevConsentScopeRef.current = consentScopeKey;
    setRunEnrichers(false);
    setAllowExternalMedia(false);
  }, [consentScopeKey]);

  // Derive realistic triggerMode & applyFilters defaults when switching routes
  useEffect(() => {
    if (prevRouteIdRef.current === routeId) return;
    prevRouteIdRef.current = routeId;
    const next = deriveRouteDefaults(savedRoute || draft);
    setTriggerMode(next.triggerMode);
    setApplyFilters(next.applyFilters);
    setAllowExternalMedia(false);
  }, [routeId, savedRoute, draft]);

  // Invalidate in-flight requests and stale simulation results whenever ANY request-affecting
  // route config field or control changes (including same-route draft edits).
  const activeRouteSignature = useMemo(() => {
    try {
      return JSON.stringify(activeRouteObj ?? null);
    } catch {
      return "";
    }
  }, [activeRouteObj]);
  const contextResetKey = `${routeId}|${activeCampaignId || ""}|${routeSource}|${triggerMode}|${applyFilters}|${runEnrichers}|${activeRouteSignature}`;
  const prevResetKeyRef = useRef<string>(contextResetKey);
  useEffect(() => {
    if (prevResetKeyRef.current === contextResetKey) return;
    prevResetKeyRef.current = contextResetKey;
    cancelInFlightAndClear(true);
    setPreviewIdx(0);
    setEnrichedIdx(0);
  }, [contextResetKey]);

  // Fetch live captured events (silently skip if restricted / 403); re-fetch on user change
  useEffect(() => {
    let cancelled = false;
    api<{ samples?: Record<string, any[]> }>("/api/v1/samples")
      .then((res) => {
        if (!cancelled && res && typeof res.samples === "object" && res.samples) {
          setLiveSamples(res.samples);
        }
      })
      .catch(() => {
        if (!cancelled) setLiveSamples({});
      });
    return () => {
      cancelled = true;
    };
  }, [currentUserId]);

  const sampleOptions = useMemo<SampleOption[]>(() => {
    const out: SampleOption[] = [];
    const liveItems: { key: string; label: string; ts: string; ev: any }[] = [];
    for (const [et, list] of Object.entries(liveSamples)) {
      if (!Array.isArray(list)) continue;
      list.forEach((ev, idx) => {
        if (!ev || typeof ev !== "object") return;
        const ts =
          typeof ev.timestamp === "string" ? ev.timestamp.slice(0, 19).replace("T", " ") : "";
        liveItems.push({
          key: `live:${et}:${idx}:${ev.event_id || ""}`,
          label: `${et}${ev.target_id ? ` [${ev.target_id}]` : ""}${ts ? ` (${ts})` : ""}`,
          ts,
          ev,
        });
      });
    }
    liveItems.sort((a, b) => b.ts.localeCompare(a.ts));
    for (const item of liveItems.slice(0, 40)) {
      out.push({ key: item.key, group: "live", label: item.label, event: item.ev });
    }

    // Backend /api/v1/schemas exports `type_catalog.types` as an array of TypeDescriptor objects
    // (also support record shape for backwards compatibility).
    const rawTypes = catalog?.type_catalog?.types;
    const typeEntries: Array<[string, any]> = Array.isArray(rawTypes)
      ? rawTypes.map((spec: any, idx: number) => [spec?.type_id || String(idx), spec])
      : Object.entries<any>(rawTypes || {});
    for (const [typeId, spec] of typeEntries) {
      if (spec && spec.sample && typeof spec.sample === "object") {
        const displayId = spec.type_id || typeId;
        out.push({
          key: `plugin:${displayId}`,
          group: "plugin",
          label: `${displayId}${spec.plugin_id ? ` (${spec.plugin_id})` : ""}`,
          event: spec.sample,
        });
      }
    }
    return out;
  }, [liveSamples, catalog]);

  // Apply preloaded event bridged from Raw Event Inspector
  useEffect(() => {
    if (!initialSimEvent?.event) return;
    hasSeededRef.current = true;
    cancelInFlightAndClear(true);
    setSelectedKey("");
    setLoadedFromLabel(initialSimEvent.label || initialSimEvent.event.event_type || "Event");
    setEventJson(JSON.stringify(initialSimEvent.event, null, 2));
    setJsonError("");
    onConsumeSimEvent?.();
  }, [initialSimEvent, onConsumeSimEvent]);

  // Seed default JSON from first available sample when editor is still empty
  useEffect(() => {
    if (hasSeededRef.current || initialSimEvent?.event || eventJson || sampleOptions.length === 0) {
      return;
    }
    const first = sampleOptions[0];
    hasSeededRef.current = true;
    setSelectedKey(first.key);
    setEventJson(JSON.stringify(first.event, null, 2));
  }, [sampleOptions, eventJson, initialSimEvent]);

  const handleSelectSample = (key: string) => {
    cancelInFlightAndClear(true);
    setSelectedKey(key);
    setLoadedFromLabel("");
    const found = sampleOptions.find((opt) => opt.key === key);
    if (found) {
      setEventJson(JSON.stringify(found.event, null, 2));
      setJsonError("");
    }
  };

  const buildDraftPayload = () => {
    const payload = { ...draft };
    delete payload.route_id;
    delete payload.paused;
    delete payload.timer_id;
    delete payload._env;
    if (!payload.campaign_id) delete payload.campaign_id;
    if (!payload.update_key) delete payload.update_key;
    if (payload.mode !== "timed") {
      delete payload.cron;
      delete payload.interval_seconds;
    } else if (payload.cron) {
      delete payload.interval_seconds;
    }
    return payload;
  };

  const canRun =
    (routeSource === "saved" && canSimulateSaved) ||
    (routeSource === "draft" && canSimulateDraft);

  const runSimulation = async () => {
    setJsonError("");
    setSimError("");

    if (!canRun) {
      setSimError(
        "You do not have permission to simulate this route definition. Select a saved route or assign a campaign you manage.",
      );
      return;
    }

    let parsed: any;
    try {
      parsed = JSON.parse(eventJson);
    } catch (err: any) {
      setResult(null);
      setJsonError(`Invalid JSON: ${err?.message || "parse error"}`);
      return;
    }
    const eventsList = Array.isArray(parsed) ? parsed : [parsed];
    if (
      eventsList.length === 0 ||
      !eventsList.every((x) => x && typeof x === "object" && !Array.isArray(x))
    ) {
      setResult(null);
      setJsonError("Provide a JSON event object or a non-empty JSON array of event objects.");
      return;
    }
    if (eventsList.length > 50) {
      setResult(null);
      setJsonError("At most 50 events can be simulated in a single run.");
      return;
    }

    const useSaved = routeSource === "saved" && canSimulateSaved;
    if (!useSaved && !draft?.formatter) {
      setResult(null);
      setSimError("Select a Formatter / Saved Template on the route before simulating.");
      return;
    }

    const body: Record<string, any> = {
      route_id: routeId.trim() || "draft_route",
      events: eventsList,
      trigger_mode: triggerMode,
      apply_filters: applyFilters,
      run_enrichers: runEnrichers && canRunLiveEnrichers,
    };
    if (!useSaved) {
      body.route = buildDraftPayload();
    } else if (body.run_enrichers) {
      body.expected_enrichers = Array.isArray(activeRouteObj?.enrichers)
        ? activeRouteObj.enrichers.map((e: any) => String(e))
        : [];
    }

    if (abortRef.current) {
      abortRef.current.abort();
    }
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++runSeqRef.current;
    setAllowExternalMedia(false);
    setRunning(true);
    try {
      const res = await api<any>("/api/v1/routes/simulate", {
        method: "POST",
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      if (unmountedRef.current || seq !== runSeqRef.current) return;
      setAllowExternalMedia(false);
      setResult(res);
      setPreviewIdx(0);
      setEnrichedIdx(0);
    } catch (err: any) {
      if (err?.name === "AbortError") return;
      if (unmountedRef.current || seq !== runSeqRef.current) return;
      const msg = err?.message || "Simulation failed";
      setResult(null);
      setSimError(msg);
      notify(msg, true);
    } finally {
      if (!unmountedRef.current && seq === runSeqRef.current) {
        abortRef.current = null;
        setRunning(false);
      }
    }
  };

  const liveOptions = sampleOptions.filter((o) => o.group === "live");
  const pluginOptions = sampleOptions.filter((o) => o.group === "plugin");
  const previews: any[] = result?.formatting?.previews || [];
  const activePreview = previews[previewIdx] || previews[0] || null;
  const enrichedEvents: any[] = result?.enrichment?.enriched_events || [];
  const hasEnrichers = Array.isArray(activeRouteObj?.enrichers) && activeRouteObj.enrichers.length > 0;
  const isPollRoute =
    (activeRouteObj?.mode === "timed" && activeRouteObj?.action === "poll") ||
    (Array.isArray(activeRouteObj?.poll_targets) && activeRouteObj.poll_targets.length > 0);

  return (
    <div className="card" data-testid="route-simulator-panel">
      <div className="row-between" style={{ marginBottom: "0.75rem" }}>
        <div>
          <h2 style={{ margin: 0, justifyContent: "flex-start" }}>
            <FlaskConical size={16} /> Route Dry-Run & Event Replay Simulator
          </h2>
          <p className="muted" style={{ margin: "0.2rem 0 0", fontSize: "0.82rem" }}>
            Trace Filter → Enrich → Format → Target Fit end-to-end against live or custom events.
          </p>
        </div>
        <span
          className={`badge ${runEnrichers ? "b-warn" : "b-info"}`}
          title={
            runEnrichers
              ? "Live enrichers enabled; no outbox rows or destination messages will be sent"
              : "Strict dry-run: no outbox rows written, no messages sent, and live enrichers skipped"
          }
        >
          <ShieldCheck size={12} style={{ verticalAlign: "-2px", marginRight: 4 }} />
          {runEnrichers
            ? "Dry-Run • Live Enrichers Enabled (No Messages Sent)"
            : "Dry-Run Only • No Messages Sent"}
        </span>
      </div>

      {loadedFromLabel && (
        <div
          className="row-between"
          style={{
            background: "var(--accent-soft)",
            border: "1px solid rgba(240,136,62,0.35)",
            borderRadius: 6,
            padding: "0.45rem 0.65rem",
            marginBottom: "0.75rem",
            fontSize: "0.8rem",
          }}
        >
          <span>
            Loaded event from Raw Event Inspector: <b>{loadedFromLabel}</b>
          </span>
          <button type="button" className="sm" onClick={() => setLoadedFromLabel("")}>
            Dismiss
          </button>
        </div>
      )}

      {isPollRoute && (
        <div
          className="muted"
          style={{
            fontSize: "0.78rem",
            marginBottom: "0.65rem",
            padding: "0.35rem 0.6rem",
            background: "var(--bg-elev)",
            border: "1px solid var(--border)",
            borderRadius: 6,
          }}
        >
          Note: This route polls targets at runtime. Simulation does not invoke live target pollers;
          the JSON event below is evaluated directly as the route payload.
        </div>
      )}

      <div className="row" style={{ alignItems: "flex-end", marginBottom: "0.5rem" }}>
        <label className="field" style={{ flex: 2, minWidth: 220, marginBottom: 0 }}>
          <span>Load Input Event (Live Captured or Plugin Sample)</span>
          <select
            aria-label="Load Input Event"
            value={selectedKey}
            onChange={(e) => handleSelectSample(e.target.value)}
          >
            <option value="">-- Custom JSON / Paste payload below --</option>
            {liveOptions.length > 0 && (
              <optgroup label={`Live Captured Events (${liveOptions.length})`}>
                {liveOptions.map((opt) => (
                  <option key={opt.key} value={opt.key}>
                    {opt.label}
                  </option>
                ))}
              </optgroup>
            )}
            {pluginOptions.length > 0 && (
              <optgroup label={`Plugin Samples (${pluginOptions.length})`}>
                {pluginOptions.map((opt) => (
                  <option key={opt.key} value={opt.key}>
                    {opt.label}
                  </option>
                ))}
              </optgroup>
            )}
          </select>
        </label>

        <label className="field" style={{ flex: 1, minWidth: 165, marginBottom: 0 }}>
          <span>Route Definition</span>
          <select
            aria-label="Route Definition"
            value={routeSource}
            onChange={(e) => setRouteSource(e.target.value as "draft" | "saved")}
          >
            <option value="draft" disabled={!canSimulateDraft}>
              Current Editor Draft{!canSimulateDraft ? " (needs campaign + route.manage)" : ""}
            </option>
            <option value="saved" disabled={!canSimulateSaved}>
              Saved Route ({canSimulateSaved ? routeId : "unsaved"})
            </option>
          </select>
        </label>

        <label className="field" style={{ flex: 1, minWidth: 145, marginBottom: 0 }}>
          <span>Trigger Mode</span>
          <select
            aria-label="Trigger Mode"
            value={triggerMode}
            onChange={(e) => setTriggerMode(e.target.value as any)}
          >
            <option value="event_driven">Event-Driven</option>
            <option value="timed">Timed / Scheduled</option>
            <option value="manual">Manual</option>
          </select>
        </label>
      </div>

      <label className="field" style={{ marginTop: "0.65rem" }}>
        <span>Input Event Payload (JSON object or array of up to 50 events — edit fields to test edge cases)</span>
        <textarea
          aria-label="Input Event Payload"
          value={eventJson}
          onChange={(e) => {
            setEventJson(e.target.value);
            if (jsonError) setJsonError("");
            cancelInFlightAndClear(true);
          }}
          rows={7}
          spellCheck={false}
          style={{
            fontFamily: 'ui-monospace, "Cascadia Code", Consolas, monospace',
            fontSize: "0.8rem",
          }}
          placeholder='{"event_type": "sensor.reading", "source_id": "demo", "target_id": "main", "data": {}}'
        />
      </label>

      {jsonError && (
        <p style={{ color: "var(--err)", fontSize: "0.82rem", margin: "-0.4rem 0 0.65rem" }}>
          {jsonError}
        </p>
      )}
      {simError && (
        <p style={{ color: "var(--err)", fontSize: "0.82rem", margin: "-0.4rem 0 0.65rem" }}>
          {simError}
        </p>
      )}
      {!canRun && (
        <p className="muted" style={{ fontSize: "0.8rem", margin: "-0.3rem 0 0.65rem" }}>
          Select a saved route or assign a campaign where you have <code>route.manage</code> +{" "}
          <code>campaign.view</code> permissions to run a simulation.
        </p>
      )}

      <div className="row-between" style={{ marginBottom: result ? "1rem" : 0 }}>
        <div className="row" style={{ gap: "1rem" }}>
          <label className="check" style={{ marginBottom: 0 }}>
            <input
              type="checkbox"
              checked={applyFilters}
              onChange={(e) => setApplyFilters(e.target.checked)}
            />
            Apply route filters
          </label>
          {hasEnrichers && (
            <label
              className="check"
              style={{ marginBottom: 0 }}
              title={
                canRunLiveEnrichers
                  ? "Allow non-preview-safe enrichers to call external APIs/providers during simulation"
                  : "Requires data.poll, card.edit, or card.create permission on this campaign"
              }
            >
              <input
                type="checkbox"
                aria-label="Run live enrichers"
                checked={runEnrichers}
                disabled={!canRunLiveEnrichers}
                onChange={(e) => setRunEnrichers(e.target.checked)}
              />
              Run live enrichers (may call external APIs)
            </label>
          )}
        </div>

        <button
          type="button"
          className="primary"
          onClick={runSimulation}
          disabled={running || !eventJson.trim() || !canRun}
        >
          <Play size={14} /> {running ? "Simulating..." : "Run Dry-Run Simulation"}
        </button>
      </div>

      {result && (
        <div style={{ borderTop: "1px solid var(--border)", paddingTop: "0.9rem" }}>
          <div className="row-between" style={{ marginBottom: "0.8rem" }}>
            <div className="row" style={{ gap: "0.6rem" }}>
              <span className={`badge b-${result.status}`}>{result.status}</span>
              <span className="tag">
                Route: <b>{result.route_id}</b>
              </span>
              <span className="tag">
                Matched: <b>{result.events_matched}/{result.events_in}</b>
              </span>
              <span className="tag">
                Messages: <b>{result.messages_out}</b>
              </span>
              <span className="tag">
                Planned Sends: <b>{result.destinations?.total_would_send ?? 0}</b>
              </span>
              <span className="tag">{result.duration_ms} ms</span>
            </div>
            {result.route_enabled === false && (
              <span className="badge b-warn">
                <AlertTriangle size={12} style={{ verticalAlign: "-2px", marginRight: 4 }} />
                Route is currently disabled
              </span>
            )}
          </div>

          {(result.skip_reason || result.error) && (
            <div
              style={{
                background: result.error ? "rgba(248,81,73,0.12)" : "rgba(210,153,34,0.12)",
                border: `1px solid ${result.error ? "rgba(248,81,73,0.4)" : "rgba(210,153,34,0.4)"}`,
                borderRadius: 6,
                padding: "0.5rem 0.7rem",
                marginBottom: "0.85rem",
                fontSize: "0.83rem",
              }}
            >
              <b>{result.error ? "Error:" : "Skipped:"}</b> {result.error || result.skip_reason}
            </div>
          )}

          {/* Stage 1: Match & Filter Checks */}
          <div className="field-row" style={{ marginBottom: "0.8rem" }}>
            <h3 style={{ marginTop: 0 }}>1. Campaign Gate & Filter Match</h3>
            {result.campaign_gate && (
              <div className="row" style={{ fontSize: "0.82rem", marginBottom: "0.5rem" }}>
                {result.campaign_gate.passed ? (
                  <CheckCircle2 size={14} color="var(--ok)" />
                ) : (
                  <XCircle size={14} color="var(--err)" />
                )}
                <b>campaign_gate:</b>
                <span>{result.campaign_gate.detail}</span>
              </div>
            )}
            {(result.filter_checks || []).map((fc: any, idx: number) => (
              <div
                key={`${fc.event_id || idx}-${idx}`}
                style={{
                  borderTop: "1px solid var(--border)",
                  paddingTop: "0.45rem",
                  marginTop: "0.45rem",
                }}
              >
                <div className="row-between" style={{ marginBottom: "0.35rem" }}>
                  <span style={{ fontSize: "0.82rem" }}>
                    <b>Event #{(fc.input_index ?? idx) + 1}:</b> <code>{fc.event_type}</code>
                    {fc.target_id ? (
                      <>
                        {" "}• target <code>{fc.target_id}</code>
                      </>
                    ) : null}
                  </span>
                  <span
                    className={`badge ${
                      fc.error ? "b-err" : fc.skipped ? "b-warn" : fc.matched ? "b-ok" : "b-err"
                    }`}
                  >
                    {fc.error ? "Filter Error" : fc.skipped ? "Skipped" : fc.matched ? "Matched" : "Filtered Out"}
                  </span>
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "0.22rem" }}>
                  {(fc.checks || []).map((chk: any, cIdx: number) => (
                    <div key={cIdx} className="row" style={{ fontSize: "0.8rem", gap: "0.4rem" }}>
                      {chk.skipped ? (
                        <AlertTriangle size={13} color="var(--warn)" />
                      ) : chk.passed ? (
                        <CheckCircle2 size={13} color="var(--ok)" />
                      ) : (
                        <XCircle size={13} color="var(--err)" />
                      )}
                      <code>{chk.name}</code>
                      <span className="muted">{chk.detail}</span>
                    </div>
                  ))}
                </div>
              </div>
            ))}
          </div>

          {/* Stage 2: Enrichment */}
          <div className="field-row" style={{ marginBottom: "0.8rem" }}>
            <div className="row-between" style={{ marginBottom: "0.4rem" }}>
              <h3 style={{ margin: 0 }}>2. Enrichment</h3>
              {enrichedEvents.length > 0 && (
                <button
                  type="button"
                  className="sm"
                  onClick={() => setShowEnriched((s) => !s)}
                >
                  {showEnriched ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                  {showEnriched ? "Hide" : "Inspect"} Enriched Payload ({enrichedEvents.length})
                </button>
              )}
            </div>
            {(result.enrichment?.steps || []).length === 0 ? (
              <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
                {result.events_matched > 0
                  ? "No enrichers configured on this route (campaign & source context attached)."
                  : "Enrichment did not run because no events matched."}
              </p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th>Event</th>
                    <th>Enricher</th>
                    <th>Status</th>
                    <th>Added Context Keys</th>
                    <th>Duration</th>
                  </tr>
                </thead>
                <tbody>
                  {result.enrichment.steps.map((step: any, i: number) => (
                    <tr key={i}>
                      <td className="muted">
                        #{typeof step.event_index === "number" ? step.event_index + 1 : 1}
                      </td>
                      <td><code>{step.enricher}</code></td>
                      <td>
                        <span
                          className={`badge ${
                            step.skipped ? "b-warn" : step.ok ? "b-ok" : "b-err"
                          }`}
                        >
                          {step.skipped ? "Skipped" : step.ok ? "OK" : "Failed"}
                        </span>
                        {step.note && (
                          <div className="muted" style={{ fontSize: "0.75rem", marginTop: 2 }}>
                            {step.note}
                          </div>
                        )}
                        {step.error && (
                          <div style={{ color: "var(--err)", fontSize: "0.75rem", marginTop: 2 }}>
                            {step.error}
                          </div>
                        )}
                      </td>
                      <td>
                        {step.added_context_keys?.length > 0 ? (
                          step.added_context_keys.map((k: string) => (
                            <span key={k} className="tag" style={{ marginRight: 4 }}>{k}</span>
                          ))
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td className="muted">{step.duration_ms} ms</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}

            {showEnriched && enrichedEvents.length > 0 && (
              <div style={{ marginTop: "0.65rem" }}>
                {enrichedEvents.length > 1 && (
                  <div className="row" style={{ marginBottom: "0.4rem" }}>
                    <span className="muted" style={{ fontSize: "0.78rem" }}>Enriched event:</span>
                    {enrichedEvents.map((ev, idx) => (
                      <button
                        key={idx}
                        type="button"
                        className={`sm ${enrichedIdx === idx ? "primary" : ""}`}
                        onClick={() => setEnrichedIdx(idx)}
                      >
                        #{idx + 1} ({ev.event_type})
                      </button>
                    ))}
                  </div>
                )}
                <RawDataExplorer
                  data={enrichedEvents[enrichedIdx] || enrichedEvents[0]}
                  maxHeight={300}
                />
              </div>
            )}
          </div>

          {/* Stage 3: Formatted Output Preview */}
          <div className="field-row" style={{ marginBottom: "0.8rem" }}>
            <div className="row-between" style={{ marginBottom: "0.5rem" }}>
              <h3 style={{ margin: 0 }}>
                3. Formatted Output Preview{" "}
                <span className="tag">{result.formatting?.formatter || draft?.formatter}</span>
              </h3>
              {previews.length > 0 && (
                <div className="row" style={{ gap: "0.3rem" }}>
                  {previewTab === "card" && (
                    <button
                      type="button"
                      className="sm"
                      onClick={() => setAllowExternalMedia((v) => !v)}
                      title="External images are blocked by default during dry-run previews"
                    >
                      <ImageIcon size={12} />{" "}
                      {allowExternalMedia ? "Hide External Media" : "Load External Media"}
                    </button>
                  )}
                  <button
                    type="button"
                    className={`sm ${previewTab === "card" ? "primary" : ""}`}
                    onClick={() => setPreviewTab("card")}
                  >
                    Card Preview
                  </button>
                  <button
                    type="button"
                    className={`sm ${previewTab === "plain" ? "primary" : ""}`}
                    onClick={() => setPreviewTab("plain")}
                  >
                    Plain Text
                  </button>
                  <button
                    type="button"
                    className={`sm ${previewTab === "json" ? "primary" : ""}`}
                    onClick={() => setPreviewTab("json")}
                  >
                    Raw Outbound JSON
                  </button>
                </div>
              )}
            </div>

            {(result.previews_truncated || result.formatting?.truncated) && (
              <div
                role="status"
                style={{
                  marginBottom: "0.55rem",
                  padding: "0.45rem 0.65rem",
                  borderRadius: 6,
                  border: "1px solid rgba(245, 158, 11, 0.45)",
                  background: "rgba(245, 158, 11, 0.1)",
                  fontSize: "0.78rem",
                }}
              >
                Showing first {result.formatting?.previews_shown ?? previews.length} of{" "}
                {result.formatting?.count ?? result.messages_out} outbound messages (preview
                truncated for performance; totals reflect all{" "}
                {result.formatting?.count ?? result.messages_out} messages).
              </div>
            )}

            {previews.length > 1 && (
              <div className="row" style={{ marginBottom: "0.5rem" }}>
                <span className="muted" style={{ fontSize: "0.78rem" }}>Message:</span>
                {previews.map((p, idx) => (
                  <button
                    key={idx}
                    type="button"
                    className={`sm ${previewIdx === idx ? "primary" : ""}`}
                    onClick={() => {
                      setPreviewIdx(idx);
                      setAllowExternalMedia(false);
                    }}
                  >
                    #{idx + 1}{" "}
                    {p.message?.title ? `— ${String(p.message.title).slice(0, 28)}` : ""}
                  </button>
                ))}
              </div>
            )}

            {!activePreview ? (
              <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
                {result.formatting?.error
                  ? `Formatter failed: ${result.formatting.error}`
                  : "No outbound messages generated."}
              </p>
            ) : previewTab === "plain" ? (
              <pre
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                  padding: "0.65rem 0.8rem",
                  margin: 0,
                  whiteSpace: "pre-wrap",
                  fontSize: "0.82rem",
                  maxHeight: 360,
                  overflow: "auto",
                }}
              >
                {activePreview.plain}
              </pre>
            ) : previewTab === "json" ? (
              <pre
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                  padding: "0.65rem 0.8rem",
                  margin: 0,
                  fontSize: "0.78rem",
                  maxHeight: 360,
                  overflow: "auto",
                }}
              >
                {JSON.stringify(activePreview.message, null, 2)}
              </pre>
            ) : (
              <div
                className="discord-embed"
                style={{ borderLeftColor: colorIntToHex(activePreview.message?.color) }}
              >
                <div className="discord-embed-title">
                  {safeExternalUrl(activePreview.html?.url) ? (
                    <a
                      href={safeExternalUrl(activePreview.html.url)!}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {activePreview.html.title}
                    </a>
                  ) : (
                    activePreview.html?.title || activePreview.message?.title
                  )}
                </div>
                {activePreview.html?.description && (
                  <div
                    className="discord-embed-desc"
                    dangerouslySetInnerHTML={{
                      __html: allowExternalMedia
                        ? activePreview.html.description
                        : stripInlineImages(activePreview.html.description),
                    }}
                  />
                )}
                {activePreview.html?.fields?.length > 0 && (
                  <div className="discord-embed-fields">
                    {activePreview.html.fields.map((f: any, idx: number) => (
                      <div key={idx} className={`discord-field ${f.inline ? "inline" : ""}`}>
                        <div className="discord-field-name">{f.name}</div>
                        <div
                          className="discord-field-val"
                          dangerouslySetInnerHTML={{
                            __html: allowExternalMedia
                              ? f.value_html
                              : stripInlineImages(f.value_html),
                          }}
                        />
                      </div>
                    ))}
                  </div>
                )}
                {safeExternalUrl(activePreview.html?.media?.[0]?.url) &&
                  (allowExternalMedia ? (
                    <img
                      src={safeExternalUrl(activePreview.html.media[0].url)!}
                      alt={activePreview.html.media[0].alt_text || "attachment"}
                      style={{
                        maxWidth: "100%",
                        maxHeight: 220,
                        borderRadius: 4,
                        marginTop: "0.55rem",
                        display: "block",
                      }}
                    />
                  ) : (
                    <div
                      className="tag"
                      style={{ marginTop: "0.55rem", display: "inline-block" }}
                    >
                      Media attachment (hidden in dry-run):{" "}
                      {activePreview.html.media[0].alt_text ||
                        safeExternalUrl(activePreview.html.media[0].url)}
                    </div>
                  ))}
                {activePreview.html?.tags?.length > 0 && (
                  <div className="row" style={{ gap: 4, marginTop: "0.45rem" }}>
                    {activePreview.html.tags.map((t: string) => (
                      <span key={t} className="tag" style={{ fontSize: "0.68rem" }}>
                        #{t}
                      </span>
                    ))}
                  </div>
                )}
                {activePreview.html?.footer && (
                  <div className="discord-embed-footer">{activePreview.html.footer}</div>
                )}
              </div>
            )}
          </div>

          {/* Stage 4: Destination Compatibility & Delivery Plan */}
          <div className="field-row" style={{ marginBottom: 0 }}>
            <h3 style={{ marginTop: 0 }}>4. Target Compatibility & Delivery Plan</h3>
            {(result.destinations?.missing_groups || []).length > 0 && (
              <div
                style={{
                  color: "var(--warn)",
                  fontSize: "0.82rem",
                  marginBottom: "0.5rem",
                }}
              >
                <AlertTriangle size={13} style={{ verticalAlign: "-2px", marginRight: 4 }} />
                Missing destination group(s):{" "}
                {result.destinations.missing_groups.map((g: string) => (
                  <code key={g} style={{ marginRight: 6 }}>{g}</code>
                ))}
              </div>
            )}
            {(result.destinations?.resolved || []).length === 0 ? (
              <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
                No targets or target bundles configured on this route.
              </p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th>Target</th>
                    <th>Delivery Plan</th>
                    <th>Post Mode / Update Key</th>
                    <th>Format Compatibility</th>
                  </tr>
                </thead>
                <tbody>
                  {result.destinations.resolved.map((dest: any) => (
                    <tr key={dest.destination_id}>
                      <td>
                        <b>{dest.destination_id}</b>
                        {dest.plugin && (
                          <div>
                            <span className="tag">{dest.plugin}</span>
                          </div>
                        )}
                      </td>
                      <td>
                        <span className={`badge ${dest.would_send ? "b-ok" : "b-warn"}`}>
                          {dest.would_send
                            ? `Would Send (${dest.coalesced_deliveries ?? dest.planned_messages?.length ?? 0})`
                            : "Skipped"}
                        </span>
                        {dest.coalesced_count > 0 && (
                          <div className="muted" style={{ fontSize: "0.74rem", marginTop: 2 }}>
                            {dest.coalesced_count} update(s) coalesced in batch
                          </div>
                        )}
                        {dest.skip_reason && (
                          <div className="muted" style={{ fontSize: "0.75rem", marginTop: 2 }}>
                            {dest.skip_reason}
                          </div>
                        )}
                      </td>
                      <td>
                        {(dest.planned_messages || []).length === 0 ? (
                          <span className="muted">—</span>
                        ) : (
                          dest.planned_messages.map((pm: any) => (
                            <div key={pm.index} style={{ fontSize: "0.78rem" }}>
                              <code>{pm.post_mode}</code>
                              {pm.update_key ? (
                                <>
                                  {" "}• key <code>{pm.update_key}</code>
                                </>
                              ) : null}
                              {pm.coalesced_in_batch && (
                                <span className="tag" style={{ marginLeft: 4 }}>coalesced</span>
                              )}
                            </div>
                          ))
                        )}
                      </td>
                      <td>
                        {dest.fit_ok === false ? (
                          <span className="badge b-err">
                            Fit Failed
                            {dest.errors?.length ? ` (${dest.errors.length})` : ""}
                          </span>
                        ) : dest.errors?.length > 0 ? (
                          <span className="badge b-err">{dest.errors.length} Error(s)</span>
                        ) : dest.warnings?.length > 0 ? (
                          <span className="badge b-warn">{dest.warnings.length} Warning(s)</span>
                        ) : dest.fit_ok === null || dest.fit_ok === undefined ? (
                          <span className="tag">Not evaluated</span>
                        ) : (
                          <span className="badge b-ok">Fit OK</span>
                        )}
                        {(dest.errors || []).map((e: string, i: number) => (
                          <div
                            key={`e-${i}`}
                            style={{ color: "var(--err)", fontSize: "0.75rem", marginTop: 2 }}
                          >
                            {e}
                          </div>
                        ))}
                        {(dest.warnings || []).map((w: string, i: number) => (
                          <div
                            key={`w-${i}`}
                            style={{ color: "var(--warn)", fontSize: "0.75rem", marginTop: 2 }}
                          >
                            {w}
                          </div>
                        ))}
                        {(dest.adaptations || []).map((a: string, i: number) => (
                          <div
                            key={`a-${i}`}
                            className="muted"
                            style={{ fontSize: "0.74rem", marginTop: 2 }}
                          >
                            {a}
                          </div>
                        ))}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
