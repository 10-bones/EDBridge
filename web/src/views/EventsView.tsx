import React, { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { api } from "../api";
import { RawDataExplorer } from "../components/RawDataExplorer";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

export const EventsView: React.FC<Props> = ({ notify }) => {
  const [samples, setSamples] = useState<Record<string, any[]>>({});
  const [types, setTypes] = useState<any[]>([]);
  const [selected, setSelected] = useState<any>(null);
  const [selectedLabel, setSelectedLabel] = useState<string>("");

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
    load();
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
        <button onClick={load}><RefreshCw size={14} /> Refresh</button>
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
