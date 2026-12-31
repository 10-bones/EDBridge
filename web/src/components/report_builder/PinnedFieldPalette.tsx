import React from "react";
import { Database, RotateCcw, X } from "lucide-react";
import { type PinnedChip, previewChipValue, resolvePath } from "./templateHelpers";

interface Props {
  pinnedChips: PinnedChip[];
  currentSampleEvent: any;
  onOpenFieldBrowser: () => void;
  onResetChips: () => void;
  onInsertExpr: (expr: string) => void;
  onRemoveChip: (expr: string) => void;
  onKeepFocus: (e: React.MouseEvent) => void;
}

export const PinnedFieldPalette: React.FC<Props> = ({
  pinnedChips,
  currentSampleEvent,
  onOpenFieldBrowser,
  onResetChips,
  onInsertExpr,
  onRemoveChip,
  onKeepFocus,
}) => (
  <div className="card">
    <h2>
      <span>Insert Field / Markup ({pinnedChips.length})</span>
      <div className="row" style={{ gap: "0.35rem" }}>
        <button type="button" className="sm primary" onClick={onOpenFieldBrowser}>
          <Database size={12} /> Browse &amp; Pin Fields
        </button>
        <button
          type="button"
          className="sm"
          title="Restore default Core Trait chips"
          onClick={onResetChips}
        >
          <RotateCcw size={11} /> Reset
        </button>
      </div>
    </h2>
    {pinnedChips.length === 0 ? (
      <p className="muted" style={{ margin: 0, fontSize: "0.82rem" }}>
        No fields pinned yet. Click <strong>Browse &amp; Pin Fields</strong> to inspect live event
        data and add fields here.
      </p>
    ) : (
      <div className="row" style={{ gap: "0.38rem" }}>
        {pinnedChips.map((chip) => {
          const liveVal = previewChipValue(currentSampleEvent, chip);
          const unavailable = Boolean(
            currentSampleEvent && chip.path && resolvePath(currentSampleEvent, chip.path) === undefined,
          );
          return (
            <span
              key={chip.expr}
              className="field-chip"
              style={unavailable ? { opacity: 0.58 } : undefined}
            >
              <button
                type="button"
                className="field-chip-btn"
                onMouseDown={onKeepFocus}
                title={
                  unavailable
                    ? `${chip.expr} — not present on current trigger event (${currentSampleEvent?.event_type || "sample"})`
                    : `${chip.expr}${liveVal ? `  →  ${liveVal}` : ""}`
                }
                onClick={() => onInsertExpr(chip.expr)}
              >
                <span className="field-chip-label">{chip.label}</span>
                {liveVal && <span className="field-chip-val">{liveVal}</span>}
              </button>
              <button
                type="button"
                className="field-chip-rm"
                title={`Remove '${chip.label}' from palette`}
                onClick={() => onRemoveChip(chip.expr)}
              >
                <X size={11} />
              </button>
            </span>
          );
        })}
      </div>
    )}
  </div>
);
