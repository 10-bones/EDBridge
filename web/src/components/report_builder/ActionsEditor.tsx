import React from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import type { MessageAction } from "../../api";

interface Props {
  actions: MessageAction[];
  routesList: string[];
  timersList: Array<{ timer_id: string; name?: string }>;
  bindSlot: (slot: string) => Record<string, any>;
  onAdd: () => void;
  onUpdate: (idx: number, patch: Partial<MessageAction>) => void;
  onMove: (idx: number, dir: -1 | 1) => void;
  onRemove: (idx: number) => void;
}

export const ActionsEditor: React.FC<Props> = ({
  actions,
  routesList,
  timersList,
  bindSlot,
  onAdd,
  onUpdate,
  onMove,
  onRemove,
}) => (
  <div style={{ marginTop: "0.75rem", paddingTop: "0.65rem", borderTop: "1px solid var(--border)" }}>
    <div className="row-between" style={{ marginBottom: "0.4rem" }}>
      <div className="row" style={{ gap: "0.4rem" }}>
        <h3
          style={{
            margin: 0,
            fontSize: "0.84rem",
            color: "var(--muted)",
            textTransform: "uppercase",
            letterSpacing: "0.04em",
          }}
        >
          Interactive Action Buttons ({actions.length}/25)
        </h3>
        <span
          className="tag"
          style={{ fontSize: "0.66rem" }}
          title="Buttons render on discord.app bot destinations and are safely ignored by plain webhooks."
        >
          discord.app
        </span>
      </div>
      <button type="button" className="sm" onClick={onAdd} disabled={actions.length >= 25}>
        <Plus size={12} /> Add Button
      </button>
    </div>
    <datalist id="rb-route-options">
      {routesList.map((rid) => (
        <option key={rid} value={rid} />
      ))}
    </datalist>
    <datalist id="rb-timer-options">
      {timersList.map((tm) => (
        <option key={tm.timer_id} value={tm.timer_id}>
          {tm.name ? `${tm.timer_id} (${tm.name})` : tm.timer_id}
        </option>
      ))}
    </datalist>
    {actions.length === 0 ? (
      <div className="muted" style={{ fontSize: "0.74rem" }}>
        Optional: attach buttons that trigger a route, fire a timer, or open a URL directly from
        Discord messages sent via a <code>discord.app</code> destination.
      </div>
    ) : (
      <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
        {actions.map((act, idx) => (
          <div
            key={idx}
            style={{
              border: "1px solid var(--border)",
              borderRadius: 6,
              padding: "0.45rem 0.55rem",
              background: "var(--bg-elev)",
            }}
          >
            <div
              className="row"
              style={{ gap: "0.35rem", flexWrap: "wrap", alignItems: "center" }}
            >
              <input
                type="text"
                {...bindSlot(`action_label:${idx}`)}
                style={{ flex: "1 1 130px", fontWeight: 600 }}
                placeholder="Button label (supports {{...}})"
                value={act.label}
                onChange={(e) => onUpdate(idx, { label: e.target.value })}
              />
              <select
                style={{ flex: "0 0 135px" }}
                value={act.action}
                onChange={(e) =>
                  onUpdate(idx, {
                    action: e.target.value as MessageAction["action"],
                  })
                }
              >
                <option value="trigger_route">Trigger Route</option>
                <option value="fire_timer">Fire Timer</option>
                <option value="link">External Link</option>
              </select>
              <input
                type="text"
                {...bindSlot(`action_ref:${idx}`)}
                style={{ flex: "1.2 1 160px" }}
                list={
                  act.action === "trigger_route"
                    ? "rb-route-options"
                    : act.action === "fire_timer"
                      ? "rb-timer-options"
                      : undefined
                }
                placeholder={
                  act.action === "link"
                    ? "https://... (supports {{...}})"
                    : act.action === "fire_timer"
                      ? "timer_id"
                      : "route_id"
                }
                value={act.ref}
                onChange={(e) => onUpdate(idx, { ref: e.target.value })}
              />
              <select
                style={{ flex: "0 0 112px" }}
                value={act.action === "link" ? "link" : act.style}
                disabled={act.action === "link"}
                onChange={(e) =>
                  onUpdate(idx, {
                    style: e.target.value as MessageAction["style"],
                  })
                }
              >
                {act.action === "link" ? (
                  <option value="link">Link</option>
                ) : (
                  <>
                    <option value="primary">Primary</option>
                    <option value="secondary">Secondary</option>
                    <option value="success">Success</option>
                    <option value="danger">Danger</option>
                  </>
                )}
              </select>
              <button
                type="button"
                className="sm"
                title="Move up"
                onClick={() => onMove(idx, -1)}
                disabled={idx === 0}
              >
                <ArrowUp size={12} />
              </button>
              <button
                type="button"
                className="sm"
                title="Move down"
                onClick={() => onMove(idx, 1)}
                disabled={idx === actions.length - 1}
              >
                <ArrowDown size={12} />
              </button>
              <button
                type="button"
                className="sm danger"
                title="Remove button"
                onClick={() => onRemove(idx)}
              >
                <Trash2 size={12} />
              </button>
            </div>
            {(() => {
              const issues: string[] = [];
              const trimmedRef = act.ref.trim();
              if (!trimmedRef) {
                issues.push(act.action === "link" ? "URL is required" : "Target ID is required");
              } else if (
                act.action === "link" &&
                !trimmedRef.includes("{{") &&
                !/^https?:\/\//i.test(trimmedRef)
              ) {
                issues.push("Link URL must start with http:// or https://");
              }
              if (act.label.length > 80) {
                issues.push(`Label exceeds 80 chars (${act.label.length}/80)`);
              }
              if (issues.length === 0) return null;
              return (
                <div style={{ color: "var(--warn)", fontSize: "0.7rem", marginTop: "0.25rem" }}>
                  {issues.join(" · ")}
                </div>
              );
            })()}
          </div>
        ))}
      </div>
    )}
  </div>
);
