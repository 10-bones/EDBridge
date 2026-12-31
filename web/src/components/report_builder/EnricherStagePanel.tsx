import React from "react";
import { Layers, Plus, Sparkles, X } from "lucide-react";

interface Props {
  availableEnrichers: string[];
  selectedEnrichers: string[];
  enriching: boolean;
  enrichedContext: Record<string, any>;
  enrichStatus: Record<string, { mode: "live" | "sample" | "error"; note?: string }>;
  stageAlias: string;
  stagedSources: Record<string, any>;
  onApplySampleEnrich: () => void;
  onRunLiveEnrich: () => void;
  onClearEnriched: () => void;
  onToggleEnricher: (id: string) => void;
  onChangeStageAlias: (alias: string) => void;
  onStageCurrentSource: () => void;
  onRemoveStagedSource: (alias: string) => void;
}

export const EnricherStagePanel: React.FC<Props> = ({
  availableEnrichers,
  selectedEnrichers,
  enriching,
  enrichedContext,
  enrichStatus,
  stageAlias,
  stagedSources,
  onApplySampleEnrich,
  onRunLiveEnrich,
  onClearEnriched,
  onToggleEnricher,
  onChangeStageAlias,
  onStageCurrentSource,
  onRemoveStagedSource,
}) => (
  <>
    {availableEnrichers.length > 0 && (
      <div
        style={{
          background: "var(--bg-elev)",
          border: "1px solid var(--border)",
          borderRadius: 6,
          padding: "0.45rem 0.6rem",
          marginBottom: "0.7rem",
        }}
      >
        <div className="row-between" style={{ gap: "0.4rem", marginBottom: "0.35rem" }}>
          <span
            style={{
              fontSize: "0.75rem",
              fontWeight: 600,
              display: "inline-flex",
              alignItems: "center",
              gap: 4,
            }}
          >
            <Layers size={12} /> Combine With Enrichers
          </span>
          <div className="row" style={{ gap: 4 }}>
            <button
              type="button"
              className="sm"
              title="Merge each checked enricher's sample data into context.* so all plugin fields are visible"
              onClick={onApplySampleEnrich}
              disabled={selectedEnrichers.length === 0}
            >
              Show All (Sample)
            </button>
            <button
              type="button"
              className="sm primary"
              title="Fetch live data from selected enrichers into context.*"
              onClick={onRunLiveEnrich}
              disabled={enriching || selectedEnrichers.length === 0}
            >
              {enriching ? "Enriching..." : "Enrich Live"}
            </button>
            {Object.keys(enrichedContext).length > 0 && (
              <button
                type="button"
                className="sm"
                title="Clear combined enricher data"
                onClick={onClearEnriched}
              >
                <X size={11} />
              </button>
            )}
          </div>
        </div>
        <div className="row" style={{ gap: "0.5rem" }}>
          {availableEnrichers.map((id) => {
            const st = enrichStatus[id];
            return (
              <label key={id} className="check" style={{ margin: 0, fontSize: "0.78rem" }}>
                <input
                  type="checkbox"
                  checked={selectedEnrichers.includes(id)}
                  onChange={() => onToggleEnricher(id)}
                />
                <code>{id}</code>
                {st?.mode === "live" && (
                  <span className="badge b-ok" style={{ fontSize: "0.65rem" }}>
                    live
                  </span>
                )}
                {st?.mode === "sample" && (
                  <span className="badge b-info" style={{ fontSize: "0.65rem" }}>
                    sample
                  </span>
                )}
                {st?.mode === "error" && (
                  <span className="badge b-err" style={{ fontSize: "0.65rem" }} title={st.note}>
                    err
                  </span>
                )}
              </label>
            );
          })}
        </div>
        <div className="muted" style={{ fontSize: "0.7rem", marginTop: "0.28rem" }}>
          Adds <code>context.&lt;plugin&gt;.*</code> fields (check the same enrichers on your Route
          for live posts).
        </div>
      </div>
    )}

    {/* Multi-Source Staging (sources.<alias>.*) */}
    <div
      style={{
        background: "var(--bg-elev)",
        border: "1px solid var(--border)",
        borderRadius: 6,
        padding: "0.42rem 0.6rem",
        marginBottom: "0.7rem",
      }}
    >
      <div className="row-between" style={{ gap: "0.4rem" }}>
        <span
          style={{
            fontSize: "0.75rem",
            fontWeight: 600,
            display: "inline-flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          <Sparkles size={12} /> Stage Extra Sources (<code>sources.*</code>)
        </span>
        <div className="row" style={{ gap: 4 }}>
          <input
            type="text"
            style={{ width: 92, padding: "0.18rem 0.4rem", fontSize: "0.74rem" }}
            placeholder="alias (e.g. sol)"
            value={stageAlias}
            onChange={(e) => onChangeStageAlias(e.target.value)}
          />
          <button
            type="button"
            className="sm"
            onClick={onStageCurrentSource}
            title="Snapshot the currently selected event into sources.<alias> so you can combine multiple sources"
          >
            <Plus size={11} /> Stage Current
          </button>
        </div>
      </div>
      {Object.keys(stagedSources).length > 0 && (
        <div className="row" style={{ gap: "0.3rem", marginTop: "0.35rem" }}>
          {Object.keys(stagedSources).map((alias) => (
            <span
              key={alias}
              className="tag"
              style={{ display: "inline-flex", alignItems: "center", gap: 4 }}
            >
              <code>sources.{alias}</code>
              <button
                type="button"
                style={{
                  background: "transparent",
                  border: 0,
                  padding: 0,
                  color: "var(--muted)",
                  cursor: "pointer",
                }}
                onClick={() => onRemoveStagedSource(alias)}
              >
                <X size={10} />
              </button>
            </span>
          ))}
        </div>
      )}
    </div>
  </>
);
