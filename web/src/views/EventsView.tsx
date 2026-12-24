import React, { useEffect, useRef, useState } from "react";
import { Pause, Play, Radio, RefreshCw } from "lucide-react";
import { api } from "../api";
import { RawDataExplorer } from "../components/RawDataExplorer";
import { subscribeStudioStream, type StreamStatus } from "../sse";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

const MAX_SAMPLES_PER_TYPE = 50;

export const EventsView: React.FC<Props> = ({ notify }) => {
  const [samples, setSamples] = useState<Record<string, any[]>>({});
  const [types, setTypes] = useState<any[]>([]);
  const [selected, setSelected] = useState<any>(null);
  const [selectedLabel, setSelectedLabel] = useState<string>("");
  const [streamStatus, setStreamStatus] = useState<StreamStatus>("connecting");
  const [streamPaused, setStreamPaused] = useState(false);
  const pausedRef = useRef(false);
  pausedRef.current = streamPaused;

  const load = async () => {
    try {
      const [sm, sc] = await Promise.all([api("/api/v1/samples"), api("/api/v1/schemas")]);
      const s = sm.samples || {};
      const t = (sc.type_catalog?.types || []).filter((x: any) => x.sample);
      setSamples(s);
      setTypes(t);
      if (!selected) {
        const liveKeys = Object.keys(s);
        if (liveKeys.length > 0 && s[liveKeys[0]].length > 0) {
          setSelected(s[liveKeys[0]][s[liveKeys[0]].length - 1]);
          setSelectedLabel(`Live: ${liveKeys[0]}`);
        } else if (t.length > 0) {
          setSelected(t[0].sample);
          setSelectedLabel(`Sample: ${t[0].type_id}`);
        }
      }
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    void load();
    const unsubscribe = subscribeStudioStream({
      onStatusChange: (next) => setStreamStatus(next),
      onEvent: (msg) => {
        if (pausedRef.current || !msg.event || !msg.event_type) return;
        const ev = msg.event;
        const evType = msg.event_type;
        setSamples((prev) => {
          const existing = prev[evType] || [];
          if (ev.event_id && existing.some((item) => item.event_id === ev.event_id)) {
            return prev;
          }
          const nextList = [...existing, ev].slice(-MAX_SAMPLES_PER_TYPE);
          return { ...prev, [evType]: nextList };
        });
      },
    });
    return () => unsubscribe();
  }, []);

  const liveEntries: { label: string; ts: string; ev: any }[] = [];
  for (const [k, list] of Object.entries(samples)) {
    for (let i = list.length - 1; i >= 0; i--) {
      liveEntries.push({
        label: k,
        ts: (list[i].timestamp || "").replace("T", " ").slice(0, 19),
        ev: list[i],
      });
    }
  }

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Raw Event Inspector</h1>
          <p>Inspect complete raw payloads, traits, context, and metadata from live captured events and plugin samples.</p>
        </div>
        <div className="row" style={{ gap: 8 }}>
          {streamStatus === "live" ? (
            <span className="badge b-ok" title="Receiving live EventBus events over SSE">
              <Radio size={12} /> {streamPaused ? "Paused" : "Live"}
            </span>
          ) : (
            <span className="tag">
              {streamStatus === "connecting" ? "Connecting..." : "Manual"}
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
          <button onClick={load}><RefreshCw size={14} /> Refresh</button>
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
                {liveEntries.map((item, idx) => (
                  <button
                    key={idx}
                    className={`nav-btn ${selected === item.ev ? "active" : ""}`}
                    onClick={() => { setSelected(item.ev); setSelectedLabel(`Live: ${item.label} (${item.ts})`); }}
                  >
                    <div style={{ display: "flex", flexDirection: "column" }}>
                      <span><b>{item.label}</b></span>
                      <span className="muted" style={{ fontSize: "0.72rem" }}>{item.ts} • {item.ev.source_id}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="card">
            <h2>Documented Plugin Samples</h2>
            <div style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
              {types.map((t) => (
                <button
                  key={t.type_id}
                  className={`nav-btn ${selected === t.sample ? "active" : ""}`}
                  onClick={() => { setSelected(t.sample); setSelectedLabel(`Sample: ${t.type_id}`); }}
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
          <h2>{selectedLabel || "Select an event"}</h2>
          <RawDataExplorer data={selected} />
        </div>
      </div>
    </div>
  );
};
