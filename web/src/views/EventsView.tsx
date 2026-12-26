import React, { useEffect, useRef, useState } from "react";
import { FlaskConical, Pause, Play, Radio, RefreshCw } from "lucide-react";
import { api } from "../api";
import { RawDataExplorer } from "../components/RawDataExplorer";
import { subscribeStudioStream, type StreamStatus } from "../sse";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  onSimulateEvent?: (ev: any, label: string) => void;
}

const MAX_SAMPLES_PER_TYPE = 50;
const MAX_EVENT_TYPES = 128;

function _eventTimestampMs(item: any): number {
  if (!item || typeof item.timestamp !== "string" || !item.timestamp) return Number.NaN;
  const parsed = Date.parse(item.timestamp);
  return Number.isFinite(parsed) ? parsed : Number.NaN;
}

function _eventDedupKey(item: any): string {
  const eid = item && typeof item.event_id === "string" ? item.event_id : "";
  if (!eid) return "";
  const src = typeof item.source_id === "string" ? item.source_id : "";
  const tgt = typeof item.target_id === "string" ? item.target_id : "";
  return `${src}\0${tgt}\0${eid}`;
}

function mergeSampleBuckets(
  prev: Record<string, any[]>,
  incoming: Record<string, any[]>,
): Record<string, any[]> {
  const next: Record<string, any[]> = Object.create(null);
  for (const key of Object.keys(prev)) {
    next[key] = prev[key];
  }
  for (const key of Object.keys(incoming)) {
    const incomingList = Array.isArray(incoming[key]) ? incoming[key] : [];
    const existing = Object.prototype.hasOwnProperty.call(next, key) ? next[key] : [];
    if (existing.length === 0) {
      next[key] = incomingList.slice(-MAX_SAMPLES_PER_TYPE);
      continue;
    }
    const seenKeys = new Set<string>();
    const combined: { item: any; order: number; ts: number }[] = [];
    let order = 0;
    for (const item of [...existing, ...incomingList]) {
      const dedupKey = _eventDedupKey(item);
      if (dedupKey) {
        if (seenKeys.has(dedupKey)) continue;
        seenKeys.add(dedupKey);
      }
      combined.push({ item, order: order++, ts: _eventTimestampMs(item) });
    }
    combined.sort((a, b) => {
      const aOk = Number.isFinite(a.ts);
      const bOk = Number.isFinite(b.ts);
      if (aOk && bOk && a.ts !== b.ts) return a.ts - b.ts;
      return a.order - b.order;
    });
    next[key] = combined.slice(-MAX_SAMPLES_PER_TYPE).map((entry) => entry.item);
  }
  const keys = Object.keys(next);
  if (keys.length > MAX_EVENT_TYPES) {
    const excess = keys.length - MAX_EVENT_TYPES;
    for (let i = 0; i < excess; i++) {
      delete next[keys[i]];
    }
  }
  return next;
}

function appendLiveEvent(
  prev: Record<string, any[]>,
  evType: string,
  ev: any,
): Record<string, any[]> {
  const hasKey = Object.prototype.hasOwnProperty.call(prev, evType);
  const existing = hasKey && Array.isArray(prev[evType]) ? prev[evType] : [];
  const evKey = _eventDedupKey(ev);
  if (evKey && existing.some((item) => _eventDedupKey(item) === evKey)) {
    return prev;
  }
  const next: Record<string, any[]> = Object.create(null);
  const keys = Object.keys(prev);
  const startIdx = !hasKey && keys.length >= MAX_EVENT_TYPES ? keys.length - MAX_EVENT_TYPES + 1 : 0;
  for (let i = startIdx; i < keys.length; i++) {
    const k = keys[i];
    if (k !== evType) next[k] = prev[k];
  }
  next[evType] = [...existing, ev].slice(-MAX_SAMPLES_PER_TYPE);
  return next;
}

export const EventsView: React.FC<Props> = ({ notify, onSimulateEvent }) => {
  const [samples, setSamples] = useState<Record<string, any[]>>(() => Object.create(null));
  const [types, setTypes] = useState<any[]>([]);
  const [selected, setSelected] = useState<any>(null);
  const [selectedLabel, setSelectedLabel] = useState<string>("");
  const [selectedLiveBucket, setSelectedLiveBucket] = useState<string>("");
  const [streamStatus, setStreamStatus] = useState<StreamStatus>("connecting");
  const [canViewEvents, setCanViewEvents] = useState<boolean>(true);
  const [authStopped, setAuthStopped] = useState<boolean>(false);
  const [streamPaused, setStreamPaused] = useState(false);
  const [pollEpoch, setPollEpoch] = useState(0);
  const streamStatusRef = useRef<StreamStatus>("connecting");
  streamStatusRef.current = streamStatus;
  const pausedRef = useRef(false);
  pausedRef.current = streamPaused;
  const selectedRef = useRef<any>(null);
  selectedRef.current = selected;
  const selectedLabelRef = useRef<string>("");
  selectedLabelRef.current = selectedLabel;
  const typesRef = useRef<any[]>([]);
  typesRef.current = types;
  const unmountedRef = useRef(false);
  const authStoppedRef = useRef(false);
  const samplesRestrictedRef = useRef(false);
  const streamAuthorizedRef = useRef(false);
  const streamRestrictedByAuthRef = useRef(false);
  const reauthAttemptedRef = useRef(false);
  const restrictionSeqRef = useRef(0);
  const authSeqRef = useRef(0);
  const latestSessionAuthSeqRef = useRef(0);
  const latestSessionFailureSeqRef = useRef(0);
  const latestRawAuthSeqRef = useRef(0);
  const latestStreamAllowedSeqRef = useRef(0);
  const latestSchemasSuccessSeqRef = useRef(0);
  const fullLoadSeqRef = useRef(0);
  const hasConnectedOnceRef = useRef(false);
  const pollTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const unsubscribeRef = useRef<(() => void) | null>(null);

  const selectEntry = (value: any, label: string, liveBucket = "") => {
    selectedRef.current = value;
    selectedLabelRef.current = label;
    setSelected(value);
    setSelectedLabel(label);
    setSelectedLiveBucket(liveBucket);
  };

  const clearRawSamplesAndSelection = () => {
    setSamples(() => Object.create(null));
    if (selectedLabelRef.current.startsWith("Live:")) {
      const fallback = typesRef.current[0];
      if (fallback) {
        selectEntry(fallback.sample, `Sample: ${fallback.type_id}`);
      } else {
        selectEntry(null, "");
      }
    }
  };

  const setAuthStoppedState = (stopped: boolean) => {
    authStoppedRef.current = stopped;
    setAuthStopped(stopped);
  };

  const stopOnAuthFailure = (authSeq?: number) => {
    restrictionSeqRef.current += 1;
    const seq = typeof authSeq === "number" ? authSeq : authSeqRef.current;
    latestSessionAuthSeqRef.current = Math.max(latestSessionAuthSeqRef.current, seq);
    latestSessionFailureSeqRef.current = Math.max(latestSessionFailureSeqRef.current, seq);
    latestRawAuthSeqRef.current = Math.max(latestRawAuthSeqRef.current, seq);
    setAuthStoppedState(true);
    samplesRestrictedRef.current = true;
    streamAuthorizedRef.current = false;
    streamRestrictedByAuthRef.current = true;
    setCanViewEvents(false);
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (unsubscribeRef.current) {
      const unsub = unsubscribeRef.current;
      unsubscribeRef.current = null;
      unsub();
    }
    clearRawSamplesAndSelection();
    streamStatusRef.current = "polling";
    setStreamStatus("polling");
  };

  const startStream = () => {
    if (unmountedRef.current || authStoppedRef.current) return;
    streamRestrictedByAuthRef.current = false;
    if (unsubscribeRef.current) {
      const prevUnsub = unsubscribeRef.current;
      unsubscribeRef.current = null;
      prevUnsub();
    }
    let currentStreamSeq = 0;
    let connectedFrameSeen = false;
    const unsubscribe = subscribeStudioStream({
      onConnectAttempt: () => {
        currentStreamSeq = ++authSeqRef.current;
        connectedFrameSeen = false;
      },
      onStatusChange: (next) => {
        streamStatusRef.current = next;
        setStreamStatus(next);
      },
      onConnected: (payload) => {
        const rawSeq = connectedFrameSeen ? ++authSeqRef.current : currentStreamSeq;
        connectedFrameSeen = true;
        if (currentStreamSeq > 0) {
          latestSessionAuthSeqRef.current = Math.max(
            latestSessionAuthSeqRef.current,
            currentStreamSeq,
          );
        }
        const allowed = payload?.can_view_events !== false;
        if (rawSeq > 0 && rawSeq <= latestRawAuthSeqRef.current) {
          if (!allowed) {
            streamAuthorizedRef.current = false;
            streamRestrictedByAuthRef.current = true;
            hasConnectedOnceRef.current = true;
            if (!samplesRestrictedRef.current && !reauthAttemptedRef.current) {
              reauthAttemptedRef.current = true;
              startStream();
            }
            return;
          }
          if (samplesRestrictedRef.current) {
            streamAuthorizedRef.current = false;
            streamRestrictedByAuthRef.current = true;
            hasConnectedOnceRef.current = true;
            if (!reauthAttemptedRef.current) {
              reauthAttemptedRef.current = true;
              startStream();
            }
            return;
          }
        }
        samplesRestrictedRef.current = !allowed;
        streamAuthorizedRef.current = allowed;
        streamRestrictedByAuthRef.current = !allowed;
        setCanViewEvents(allowed);
        if (!allowed) {
          restrictionSeqRef.current += 1;
          if (rawSeq > 0) {
            latestRawAuthSeqRef.current = Math.max(latestRawAuthSeqRef.current, rawSeq);
          }
          reauthAttemptedRef.current = false;
          if (pollTimerRef.current) {
            clearInterval(pollTimerRef.current);
            pollTimerRef.current = null;
          }
          clearRawSamplesAndSelection();
        } else {
          if (rawSeq > 0) {
            latestStreamAllowedSeqRef.current = Math.max(
              latestStreamAllowedSeqRef.current,
              rawSeq,
            );
          }
          if (hasConnectedOnceRef.current && !pausedRef.current) {
            void load(true);
          }
        }
        hasConnectedOnceRef.current = true;
      },
      onEvent: (msg) => {
        if (pausedRef.current || samplesRestrictedRef.current || !msg.event || !msg.event_type) {
          return;
        }
        setSamples((prev) => appendLiveEvent(prev, msg.event_type, msg.event));
      },
      onAuthError: (code) => {
        const errSeq = currentStreamSeq || authSeqRef.current;
        if (code === 401) {
          const sessionStale =
            currentStreamSeq > 0 && currentStreamSeq <= latestSessionAuthSeqRef.current;
          if (sessionStale) {
            streamAuthorizedRef.current = false;
            streamRestrictedByAuthRef.current = true;
            if (
              currentStreamSeq >
              Math.max(latestRawAuthSeqRef.current, latestStreamAllowedSeqRef.current)
            ) {
              restrictionSeqRef.current += 1;
              latestRawAuthSeqRef.current = Math.max(
                latestRawAuthSeqRef.current,
                currentStreamSeq,
              );
              samplesRestrictedRef.current = true;
              setCanViewEvents(false);
              if (pollTimerRef.current) {
                clearInterval(pollTimerRef.current);
                pollTimerRef.current = null;
              }
              clearRawSamplesAndSelection();
            }
            return;
          }
          stopOnAuthFailure(errSeq);
        } else {
          const rawStale =
            currentStreamSeq > 0 && currentStreamSeq <= latestRawAuthSeqRef.current;
          if (rawStale) {
            streamAuthorizedRef.current = false;
            streamRestrictedByAuthRef.current = true;
            return;
          }
          restrictionSeqRef.current += 1;
          latestSessionAuthSeqRef.current = Math.max(latestSessionAuthSeqRef.current, errSeq);
          latestRawAuthSeqRef.current = Math.max(latestRawAuthSeqRef.current, errSeq);
          samplesRestrictedRef.current = true;
          streamAuthorizedRef.current = false;
          streamRestrictedByAuthRef.current = true;
          setCanViewEvents(false);
          if (pollTimerRef.current) {
            clearInterval(pollTimerRef.current);
            pollTimerRef.current = null;
          }
          clearRawSamplesAndSelection();
        }
      },
    });
    unsubscribeRef.current = unsubscribe;
  };

  const markSamplesRestricted = (reauthStream: boolean) => {
    restrictionSeqRef.current += 1;
    samplesRestrictedRef.current = true;
    setCanViewEvents(false);
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    clearRawSamplesAndSelection();
    if (reauthStream && streamAuthorizedRef.current && !reauthAttemptedRef.current) {
      reauthAttemptedRef.current = true;
      streamAuthorizedRef.current = false;
      startStream();
    }
  };

  const load = async (samplesOnly = false, forceProbeSamples = false) => {
    if (authStoppedRef.current && !forceProbeSamples) return;
    const fullLoadSeq = samplesOnly ? fullLoadSeqRef.current : ++fullLoadSeqRef.current;
    let samplesAcceptedRestrictionSeq = -1;
    let s: Record<string, any[]> = {};
    if (!samplesRestrictedRef.current || forceProbeSamples) {
      const samplesSeq = ++authSeqRef.current;
      try {
        const sm = await api("/api/v1/samples");
        if (
          unmountedRef.current ||
          samplesSeq <= latestRawAuthSeqRef.current ||
          samplesSeq <= latestSessionFailureSeqRef.current
        ) {
          s = {};
        } else {
          latestSessionAuthSeqRef.current = Math.max(
            latestSessionAuthSeqRef.current,
            samplesSeq,
          );
          latestRawAuthSeqRef.current = Math.max(latestRawAuthSeqRef.current, samplesSeq);
          setAuthStoppedState(false);
          samplesRestrictedRef.current = false;
          reauthAttemptedRef.current = false;
          setCanViewEvents(true);
          samplesAcceptedRestrictionSeq = restrictionSeqRef.current;
          s = sm.samples && typeof sm.samples === "object" ? sm.samples : {};
          setSamples((prev) => mergeSampleBuckets(prev, s));
          if (!pollTimerRef.current && streamStatusRef.current !== "live") {
            setPollEpoch((n) => n + 1);
          }
          if (streamRestrictedByAuthRef.current && !streamAuthorizedRef.current) {
            streamRestrictedByAuthRef.current = false;
            startStream();
          }
        }
      } catch (err: any) {
        if (unmountedRef.current) return;
        if (err?.status === 401) {
          if (samplesSeq > latestSessionAuthSeqRef.current) {
            stopOnAuthFailure(samplesSeq);
            if (!samplesOnly) notify(err.message, true);
            return;
          }
          if (
            samplesSeq >
            Math.max(latestRawAuthSeqRef.current, latestStreamAllowedSeqRef.current)
          ) {
            latestRawAuthSeqRef.current = samplesSeq;
            markSamplesRestricted(true);
          }
          if (authStoppedRef.current) return;
        } else if (err?.status === 403) {
          if (samplesSeq > latestSessionAuthSeqRef.current) {
            latestSessionAuthSeqRef.current = samplesSeq;
          }
          if (samplesSeq > latestRawAuthSeqRef.current) {
            latestRawAuthSeqRef.current = samplesSeq;
            markSamplesRestricted(true);
          }
        } else if (!samplesOnly && samplesSeq > latestRawAuthSeqRef.current) {
          notify(err.message, true);
        }
      }
    }

    if (samplesOnly) return;

    const schemasSeq = ++authSeqRef.current;
    try {
      const sc = await api("/api/v1/schemas");
      if (
        unmountedRef.current ||
        schemasSeq <= latestSessionFailureSeqRef.current
      ) {
        return;
      }
      if (schemasSeq > latestSessionAuthSeqRef.current) {
        latestSessionAuthSeqRef.current = schemasSeq;
        if (authStoppedRef.current) {
          setAuthStoppedState(false);
        }
      }
      if (schemasSeq > latestSchemasSuccessSeqRef.current) {
        latestSchemasSuccessSeqRef.current = schemasSeq;
        const t = (sc.type_catalog?.types || []).filter((x: any) => x.sample);
        typesRef.current = t;
        setTypes(t);
      }

      if (!selectedRef.current && fullLoadSeq === fullLoadSeqRef.current) {
        const canSelectLocalSamples =
          !samplesRestrictedRef.current &&
          samplesAcceptedRestrictionSeq === restrictionSeqRef.current;
        const liveKeys = canSelectLocalSamples ? Object.keys(s) : [];
        const activeTypes = typesRef.current;
        if (liveKeys.length > 0 && Array.isArray(s[liveKeys[0]]) && s[liveKeys[0]].length > 0) {
          selectEntry(
            s[liveKeys[0]][s[liveKeys[0]].length - 1],
            `Live: ${liveKeys[0]}`,
            liveKeys[0],
          );
        } else if (activeTypes.length > 0) {
          selectEntry(activeTypes[0].sample, `Sample: ${activeTypes[0].type_id}`);
        }
      }
    } catch (err: any) {
      if (unmountedRef.current) return;
      if (err?.status === 401) {
        if (schemasSeq > latestSessionAuthSeqRef.current) {
          stopOnAuthFailure(schemasSeq);
          notify(err.message, true);
        }
        return;
      }
      if (fullLoadSeq === fullLoadSeqRef.current) {
        notify(err.message, true);
      }
    }
  };

  useEffect(() => {
    unmountedRef.current = false;
    void load(false);
    startStream();
    return () => {
      unmountedRef.current = true;
      if (unsubscribeRef.current) {
        unsubscribeRef.current();
        unsubscribeRef.current = null;
      }
    };
  }, []);

  const transportNotLive = streamStatus !== "live";

  useEffect(() => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (
      authStoppedRef.current ||
      samplesRestrictedRef.current ||
      !canViewEvents ||
      streamPaused ||
      !transportNotLive
    ) {
      return;
    }
    pollTimerRef.current = setInterval(() => {
      if (!authStoppedRef.current && !samplesRestrictedRef.current && !pausedRef.current) {
        void load(true);
      }
    }, 5000);
    return () => {
      if (pollTimerRef.current) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, [transportNotLive, streamPaused, canViewEvents, authStopped, pollEpoch]);

  const liveEntries: { label: string; ts: string; ev: any }[] = [];
  for (const k of Object.keys(samples)) {
    const list = samples[k];
    if (!Array.isArray(list)) continue;
    for (let i = list.length - 1; i >= 0; i--) {
      liveEntries.push({
        label: k,
        ts: (list[i].timestamp || "").replace("T", " ").slice(0, 19),
        ev: list[i],
      });
    }
  }

  const liveSelectionBlocked = !canViewEvents && selectedLabel.startsWith("Live:");
  const displayedSelected = liveSelectionBlocked ? (types[0]?.sample ?? null) : selected;
  const displayedSelectedLabel = liveSelectionBlocked
    ? types[0]
      ? `Sample: ${types[0].type_id}`
      : ""
    : selectedLabel;
  const displayedLiveBucket = liveSelectionBlocked ? "" : selectedLiveBucket;

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Raw Event Inspector</h1>
          <p>Inspect complete raw payloads, traits, context, and metadata from live captured events and plugin samples.</p>
        </div>
        <div className="row" style={{ gap: 8 }}>
          {authStopped ? (
            <span className="tag" title="Authentication required to stream or poll events">
              Auth Required
            </span>
          ) : !canViewEvents && streamStatus !== "connecting" ? (
            <span className="tag" title="Operator or admin role required for live raw event payloads">
              Restricted
            </span>
          ) : streamStatus === "live" ? (
            <span className="badge b-ok" title="Receiving live EventBus events over SSE">
              <Radio size={12} /> {streamPaused ? "Paused" : "Live"}
            </span>
          ) : (
            <span className="tag">
              {streamStatus === "connecting" ? "Connecting..." : streamPaused ? "Paused" : "Polling"}
            </span>
          )}
          <button className="sm" onClick={() => setStreamPaused((p) => !p)}>
            {streamPaused ? (
              <>
                <Play size={13} /> Resume Stream
              </>
            ) : (
              <>
                <Pause size={13} /> Pause Stream
              </>
            )}
          </button>
          <button onClick={() => void load(false, true)}><RefreshCw size={14} /> Refresh</button>
        </div>
      </div>

      <div className="split" style={{ gridTemplateColumns: "0.75fr 1.25fr" }}>
        <div>
          <div className="card">
            <h2>Live Captured Events ({liveEntries.length})</h2>
            {liveEntries.length === 0 ? (
              <p className="muted">No live events captured yet since startup. Send an ingest event, wait for a source stream, or trigger a poll.</p>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: "0.35rem", maxHeight: 280, overflowY: "auto" }}>
                {liveEntries.map((item, idx) => {
                  const selKey = _eventDedupKey(displayedSelected);
                  const isActive =
                    displayedLiveBucket === item.label &&
                    (displayedSelected === item.ev ||
                      (Boolean(selKey) && selKey === _eventDedupKey(item.ev)));
                  return (
                    <button
                      key={idx}
                      className={`nav-btn ${isActive ? "active" : ""}`}
                      onClick={() =>
                        selectEntry(item.ev, `Live: ${item.label} (${item.ts})`, item.label)
                      }
                    >
                      <div style={{ display: "flex", flexDirection: "column" }}>
                        <span><b>{item.label}</b></span>
                        <span className="muted" style={{ fontSize: "0.72rem" }}>{item.ts} • {item.ev.source_id}</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          <div className="card">
            <h2>Documented Plugin Samples</h2>
            <div style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
              {types.map((t) => (
                <button
                  key={t.type_id}
                  className={`nav-btn ${displayedSelected === t.sample ? "active" : ""}`}
                  onClick={() => selectEntry(t.sample, `Sample: ${t.type_id}`)}
                >
                  <div style={{ display: "flex", flexDirection: "column" }}>
                    <span><b>{t.type_id}</b></span>
                    <span className="muted" style={{ fontSize: "0.72rem" }}>{t.plugin_id} • traits: {(t.traits || []).join(", ") || "none"}</span>
                  </div>
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="card">
          <div className="row-between" style={{ marginBottom: "0.75rem" }}>
            <h2 style={{ margin: 0 }}>{displayedSelectedLabel || "Select an event"}</h2>
            {displayedSelected && onSimulateEvent && (
              <button
                type="button"
                className="sm primary"
                onClick={() =>
                  onSimulateEvent(
                    displayedSelected,
                    displayedSelectedLabel || displayedSelected.event_type || "event",
                  )
                }
              >
                <FlaskConical size={13} /> Test in Route Simulator
              </button>
            )}
          </div>
          <RawDataExplorer data={displayedSelected} />
        </div>
      </div>
    </div>
  );
};
