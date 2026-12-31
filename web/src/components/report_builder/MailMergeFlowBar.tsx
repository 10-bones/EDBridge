import React from "react";
import { ArrowRight, RefreshCw, Send, Wand2, Zap } from "lucide-react";
import type { DestinationFormatSpec, ReportTemplate } from "../../api";

interface Props {
  draft: ReportTemplate;
  groupedTriggerTypes: Record<string, any[]>;
  extraLiveEventTypes: string[];
  destinationsList: Array<{ destination_id: string; plugin: string }>;
  destinationFormats: Record<string, DestinationFormatSpec>;
  activeConfiguredDest?: { destination_id: string; plugin: string } | null;
  activeTypeDescriptor?: any;
  currentSampleEvent: any;
  activeFormat: DestinationFormatSpec;
  preview: any;
  totalChars: number;
  probingFormat: boolean;
  onSelectTriggerType: (typeId: string) => void;
  onSelectTargetDestination: (dest: string) => void;
  onProbeDestination: () => void;
  onBindFromSample: (eventType: string) => void;
  onTrimToFit: () => void;
}

export const MailMergeFlowBar: React.FC<Props> = ({
  draft,
  groupedTriggerTypes,
  extraLiveEventTypes,
  destinationsList,
  destinationFormats,
  activeConfiguredDest,
  activeTypeDescriptor,
  currentSampleEvent,
  activeFormat,
  preview,
  totalChars,
  probingFormat,
  onSelectTriggerType,
  onSelectTargetDestination,
  onProbeDestination,
  onBindFromSample,
  onTrimToFit,
}) => {
  const fc = preview?.format_check;
  const renderedTotal: number = fc?.counts?.total ?? totalChars;
  const hardLimit = activeFormat.max_total_chars || activeFormat.max_body_chars;
  const pct = hardLimit ? Math.min(100, Math.round((renderedTotal / hardLimit) * 100)) : 0;
  const isErr = Boolean(fc && !fc.ok) || Boolean(hardLimit && renderedTotal > hardLimit);
  const isWarn =
    !isErr &&
    (Boolean(fc?.warnings?.length) ||
      Boolean(
        activeFormat.recommended_body_chars && renderedTotal > activeFormat.recommended_body_chars,
      ));

  return (
    <div
      style={{
        background: "var(--bg-elev)",
        border: "1px solid var(--border)",
        borderRadius: 6,
        padding: "0.52rem 0.65rem",
        marginBottom: "0.6rem",
      }}
    >
      <div
        className="row"
        style={{ gap: "0.55rem", alignItems: "center", justifyContent: "space-between" }}
      >
        {/* FROM: Trigger Event */}
        <div className="row" style={{ gap: "0.4rem", flex: 1, minWidth: 220 }}>
          <span
            style={{
              fontSize: "0.73rem",
              fontWeight: 700,
              textTransform: "uppercase",
              letterSpacing: "0.04em",
              color: "var(--info)",
              display: "inline-flex",
              alignItems: "center",
              gap: 3,
              whiteSpace: "nowrap",
            }}
          >
            <Zap size={12} /> From
          </span>
          <select
            style={{
              width: "auto",
              flex: 1,
              minWidth: 165,
              maxWidth: 260,
              padding: "0.22rem 0.42rem",
              fontSize: "0.77rem",
            }}
            value={draft.target_type || ""}
            title="Select which trigger event supplies mail-merge fields for this post"
            onChange={(e) => onSelectTriggerType(e.target.value)}
          >
            <option value="">Any event (generic)</option>
            {Object.entries(groupedTriggerTypes).map(([pid, list]) => (
              <optgroup key={pid} label={`Plugin: ${pid}`}>
                {list.map((t) => (
                  <option key={t.type_id} value={t.type_id}>
                    {t.type_id}
                  </option>
                ))}
              </optgroup>
            ))}
            {extraLiveEventTypes.length > 0 && (
              <optgroup label="Live Captured Events">
                {extraLiveEventTypes.map((et) => (
                  <option key={et} value={et}>
                    {et}
                  </option>
                ))}
              </optgroup>
            )}
          </select>
        </div>

        <ArrowRight size={14} className="muted" style={{ flexShrink: 0 }} />

        {/* TO: Target Destination & Format Profile */}
        <div className="row" style={{ gap: "0.4rem", flex: 1, minWidth: 230 }}>
          <span
            style={{
              fontSize: "0.73rem",
              fontWeight: 700,
              textTransform: "uppercase",
              letterSpacing: "0.04em",
              color: "var(--accent)",
              display: "inline-flex",
              alignItems: "center",
              gap: 3,
              whiteSpace: "nowrap",
            }}
          >
            <Send size={11} /> To
          </span>
          <select
            style={{
              width: "auto",
              flex: 1,
              minWidth: 170,
              maxWidth: 260,
              padding: "0.22rem 0.42rem",
              fontSize: "0.77rem",
            }}
            value={draft.target_destination || ""}
            title="Select the target destination server/format — dynamically adjusts character limits, editor guidelines, and live preview"
            onChange={(e) => onSelectTargetDestination(e.target.value)}
          >
            {destinationsList.length > 0 && (
              <optgroup label="Configured Destinations">
                {destinationsList.map((d) => (
                  <option key={d.destination_id} value={d.destination_id}>
                    {d.destination_id} ({d.plugin})
                  </option>
                ))}
              </optgroup>
            )}
            <optgroup label="Destination Format Profiles">
              {Object.entries(destinationFormats).map(([sinkType, spec]) => (
                <option key={sinkType} value={sinkType}>
                  {spec.display_name || sinkType} ({sinkType})
                </option>
              ))}
            </optgroup>
          </select>
          {activeConfiguredDest && (
            <button
              type="button"
              className="sm"
              disabled={probingFormat}
              title="Query live server format limits and capabilities for this destination"
              onClick={onProbeDestination}
            >
              <RefreshCw size={11} /> {probingFormat ? "..." : "Query"}
            </button>
          )}
        </div>
      </div>

      {/* Traits + Bind shortcut */}
      {(activeTypeDescriptor?.traits?.length > 0 ||
        (currentSampleEvent?.event_type && draft.target_type !== currentSampleEvent.event_type)) && (
        <div className="row-between" style={{ gap: "0.4rem", marginTop: "0.35rem" }}>
          <div className="row" style={{ gap: 4 }}>
            {activeTypeDescriptor?.traits?.map((tr: string) => (
              <span
                key={tr}
                className="badge b-ok"
                style={{ fontSize: "0.63rem", padding: "0.03rem 0.34rem" }}
                title={`Core trait '${tr}' is guaranteed on ${activeTypeDescriptor.type_id}`}
              >
                {tr}
              </span>
            ))}
            {activeTypeDescriptor?.description && (
              <span className="muted" style={{ fontSize: "0.7rem" }}>
                {activeTypeDescriptor.description}
              </span>
            )}
          </div>
          {currentSampleEvent?.event_type && draft.target_type !== currentSampleEvent.event_type && (
            <button
              type="button"
              className="sm"
              onClick={() => onBindFromSample(currentSampleEvent.event_type)}
            >
              Bind From → {currentSampleEvent.event_type}
            </button>
          )}
        </div>
      )}

      {/* Destination Format Guidelines & Live Budget Meter */}
      <div
        style={{
          marginTop: "0.45rem",
          paddingTop: "0.42rem",
          borderTop: "1px solid var(--border)",
        }}
      >
        <div className="row-between" style={{ gap: "0.4rem", fontSize: "0.73rem" }}>
          <div className="row" style={{ gap: "0.35rem" }}>
            <span className="tag" style={{ fontWeight: 600 }}>
              {activeFormat.display_name}
            </span>
            <span className="tag">{activeFormat.markup}</span>
            <span
              className={`badge ${activeFormat.source === "queried" ? "b-ok" : activeFormat.source === "manifest" ? "b-info" : "b-warn"}`}
              style={{ fontSize: "0.63rem" }}
              title={
                activeFormat.source === "queried"
                  ? "Format limits verified by live server query"
                  : activeFormat.source === "manifest"
                    ? "Declared in plugin manifest metadata"
                    : "Plugin did not declare format limits; conservative defaults applied"
              }
            >
              {activeFormat.source === "queried"
                ? "live queried"
                : activeFormat.source === "manifest"
                  ? "manifest spec"
                  : "default fallback"}
            </span>
            {fc?.counts?.segments ? (
              <span
                className={`badge ${fc.counts.segments > 1 ? "b-warn" : "b-ok"}`}
                style={{ fontSize: "0.64rem" }}
              >
                {fc.counts.segments} SMS segment{fc.counts.segments === 1 ? "" : "s"}
              </span>
            ) : null}
          </div>
          <div className="row" style={{ gap: "0.4rem" }}>
            <span
              style={{
                color: isErr ? "var(--err)" : isWarn ? "var(--warn)" : "var(--muted)",
                fontFamily: "ui-monospace, Consolas, monospace",
              }}
            >
              {renderedTotal.toLocaleString()}
              {hardLimit ? ` / ${hardLimit.toLocaleString()}` : ""} chars
              {activeFormat.recommended_body_chars
                ? ` (rec ≤ ${activeFormat.recommended_body_chars.toLocaleString()})`
                : ""}
            </span>
            {(isErr || (activeFormat.max_fields === 0 && draft.fields.length > 0)) && (
              <button
                type="button"
                className="sm primary"
                title="Automatically adapt fields and lengths to fit this destination's requirements"
                onClick={onTrimToFit}
              >
                <Wand2 size={11} /> Fit to Format
              </button>
            )}
          </div>
        </div>

        {hardLimit && (
          <div className="format-budget-track">
            <div
              className={`format-budget-fill ${isErr ? "err" : isWarn ? "warn" : ""}`}
              style={{ width: `${pct}%` }}
            />
          </div>
        )}

        {activeFormat.notes && (
          <div className="muted" style={{ fontSize: "0.71rem" }}>
            {activeFormat.notes}
          </div>
        )}

        {fc?.errors?.length > 0 && (
          <div style={{ color: "var(--err)", fontSize: "0.72rem", marginTop: "0.25rem" }}>
            {fc.errors.map((e: string, i: number) => (
              <div key={i}>• {e}</div>
            ))}
          </div>
        )}
        {fc?.warnings?.length > 0 && (
          <div style={{ color: "var(--warn)", fontSize: "0.72rem", marginTop: "0.2rem" }}>
            {fc.warnings.map((w: string, i: number) => (
              <div key={i}>• {w}</div>
            ))}
          </div>
        )}
        {fc?.adaptations?.length > 0 && (
          <div className="muted" style={{ fontSize: "0.71rem", marginTop: "0.18rem" }}>
            {fc.adaptations.join(" · ")}
          </div>
        )}
      </div>
    </div>
  );
};
