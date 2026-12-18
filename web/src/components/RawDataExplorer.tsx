import React, { useMemo, useState } from "react";
import { Check, ChevronDown, ChevronRight, Copy, Pin, Plus, Search } from "lucide-react";

export interface FlatEntry {
  path: string;
  section: string;
  type: string;
  preview: string;
  rawValue: any;
  insertExpr: string;
}

export interface PinnedFieldInput {
  label: string;
  expr: string;
  path: string;
}

const FILTER_OPTIONS = [
  { value: "auto", label: "Auto" },
  { value: "raw", label: "Raw (no filter)" },
  { value: "number", label: "Number (1,234)" },
  { value: "compact", label: "Compact (22.8B)" },
  { value: "round", label: "Round (int)" },
  { value: "percent", label: "Percent (50.0%)" },
  { value: "progress_bar:12", label: "Progress bar" },
  { value: "relative", label: "Relative time" },
  { value: "datetime", label: "UTC date/time" },
  { value: "upper", label: "UPPERCASE" },
  { value: "lower", label: "lowercase" },
  { value: "title", label: "Title Case" },
  { value: "top_list:6", label: "Top list (6)" },
  { value: "top_list:12", label: "Top list (12)" },
  { value: "join", label: "Join (, )" },
  { value: "join:\\n", label: "Join (lines)" },
];

export function suggestFieldLabel(path: string): string {
  const cleaned = path
    .replace(/^(data|traits|event)\./, "")
    .replace(/\[\]/g, "")
    .replace(/\.0\b/g, "");
  const parts = cleaned.split(".").filter(Boolean);
  const tail = parts.slice(-2);
  const human = (s: string) =>
    s
      .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
      .replace(/_/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
  return tail.map(human).join(" ") || path;
}

function buildExpr(entry: FlatEntry, filter: string): string {
  if (filter === "auto") return entry.insertExpr;
  // Extract core expression inside {{ ... }}
  const inner = entry.insertExpr.replace(/^\{\{\s*/, "").replace(/\s*\}\}$/, "");
  const head = inner.split("|")[0].trim();
  if (filter === "raw") return `{{${head}}}`;
  if (filter === "progress_bar:12") return `\`{{${head} | progress_bar:12}}\``;
  return `{{${head} | ${filter}}}`;
}

function flattenObject(obj: any, prefix = "", out: FlatEntry[] = []): FlatEntry[] {
  if (obj === null || obj === undefined) return out;
  if (Array.isArray(obj)) {
    const section = prefix.split(".")[0] || "root";
    out.push({
      path: prefix,
      section,
      type: `array(${obj.length})`,
      preview: obj.length ? JSON.stringify(obj[0]).slice(0, 80) : "[]",
      rawValue: obj,
      insertExpr: `{{count(${prefix})}}`,
    });
    if (obj.length > 0 && typeof obj[0] === "object" && obj[0] !== null) {
      for (const [k, v] of Object.entries(obj[0])) {
        const wPath = `${prefix}[].${k}`;
        const isNum = typeof v === "number";
        const vals = obj.map((x: any) => x?.[k]);
        out.push({
          path: wPath,
          section,
          type: isNum ? "list<number>" : `list<${typeof v}>`,
          preview: vals.slice(0, 3).map((x: any) => (typeof x === "object" ? JSON.stringify(x) : String(x ?? ""))).join(", "),
          rawValue: vals,
          insertExpr: isNum ? `{{sum(${wPath}) | number}}` : `{{join(${wPath})}}`,
        });
      }
      flattenObject(obj[0], `${prefix}.0`, out);
    }
    return out;
  }
  if (typeof obj === "object") {
    const keys = Object.keys(obj);
    if (prefix) {
      const section = prefix.split(".")[0] || "root";
      const allNums = keys.length > 0 && keys.every((k) => typeof obj[k] === "number");
      if (allNums) {
        out.push({
          path: prefix,
          section,
          type: `map<number>(${keys.length})`,
          preview: keys.slice(0, 4).map((k) => `${k}: ${obj[k]}`).join(", "),
          rawValue: obj,
          insertExpr: `{{${prefix} | top_list:6}}`,
        });
      }
    }
    for (const k of keys) {
      const next = prefix ? `${prefix}.${k}` : k;
      flattenObject(obj[k], next, out);
    }
    return out;
  }
  const section = prefix.split(".")[0] || "root";
  const t = typeof obj;
  let expr = `{{${prefix}}}`;
  if (t === "number") expr = `{{${prefix} | number}}`;
  else if (t === "string" && /^\d{4}-\d{2}-\d{2}T/.test(obj)) expr = `{{${prefix} | relative}}`;
  out.push({
    path: prefix,
    section,
    type: t,
    preview: String(obj).slice(0, 100),
    rawValue: obj,
    insertExpr: expr,
  });
  return out;
}

export type FieldAvailability = "always" | "session" | "event" | "optional";

const AVAIL_META: Record<FieldAvailability, { label: string; cls: string; tip: string }> = {
  always: { label: "always", cls: "b-ok", tip: "Available on every card (cached API, trait, or campaign constant)" },
  session: { label: "session", cls: "b-info", tip: "Maintained continuously from your ED journal & companion files" },
  event: { label: "event", cls: "b-warn", tip: "Only present when this specific trigger event fires" },
  optional: { label: "optional", cls: "b-disabled", tip: "May be empty depending on game state — use | default:... or {{#if}}" },
};

interface Props {
  data: any;
  onInsert?: (expr: string) => void;
  onTogglePin?: (entry: PinnedFieldInput) => void;
  pinnedExprs?: Set<string>;
  availabilityFor?: (path: string) => FieldAvailability;
  title?: string;
  maxHeight?: number;
}

export const RawDataExplorer: React.FC<Props> = ({
  data,
  onInsert,
  onTogglePin,
  pinnedExprs,
  availabilityFor,
  title,
  maxHeight = 440,
}) => {
  const [mode, setMode] = useState<"paths" | "json">("paths");
  const [query, setQuery] = useState("");
  const [section, setSection] = useState<string>("all");
  const [availFilter, setAvailFilter] = useState<string>("all");
  const [copied, setCopied] = useState(false);
  const [expandedPath, setExpandedPath] = useState<string | null>(null);
  const [draftLabel, setDraftLabel] = useState("");
  const [draftFilter, setDraftFilter] = useState("auto");

  const entries = useMemo(() => flattenObject(data), [data]);
  const sections = useMemo(() => {
    const s = new Set(entries.map((e) => e.section));
    return ["all", ...Array.from(s)];
  }, [entries]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return entries.filter((e) => {
      if (section !== "all" && e.section !== section) return false;
      if (availabilityFor && availFilter !== "all" && availabilityFor(e.path) !== availFilter) return false;
      if (!q) return true;
      return e.path.toLowerCase().includes(q) || e.preview.toLowerCase().includes(q);
    });
  }, [entries, query, section, availFilter, availabilityFor]);

  const copyJson = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // clipboard unavailable
    }
  };

  const toggleExpand = (e: FlatEntry) => {
    if (expandedPath === e.path) {
      setExpandedPath(null);
    } else {
      setExpandedPath(e.path);
      setDraftLabel(suggestFieldLabel(e.path));
      setDraftFilter("auto");
    }
  };

  if (!data) {
    return <p className="muted">No event data selected.</p>;
  }

  const hasActions = Boolean(onInsert || onTogglePin);
  const colSpan = 3 + (hasActions ? 1 : 0);

  return (
    <div>
      <div className="row-between" style={{ marginBottom: "0.5rem" }}>
        <div className="row">
          {title && <h3 style={{ margin: 0 }}>{title}</h3>}
          <button type="button" className={`sm ${mode === "paths" ? "primary" : ""}`} onClick={() => setMode("paths")}>
            Field Paths ({entries.length})
          </button>
          <button type="button" className={`sm ${mode === "json" ? "primary" : ""}`} onClick={() => setMode("json")}>
            Raw JSON
          </button>
        </div>
        <button type="button" className="sm" onClick={copyJson}>
          <Copy size={12} /> {copied ? "Copied!" : "Copy JSON"}
        </button>
      </div>

      {mode === "json" ? (
        <pre className="code-box" style={{ maxHeight }}>{JSON.stringify(data, null, 2)}</pre>
      ) : (
        <div>
          <div className="row" style={{ marginBottom: "0.5rem" }}>
            <div style={{ position: "relative", flex: 1 }}>
              <Search size={13} style={{ position: "absolute", left: 8, top: 9, color: "var(--muted)" }} />
              <input
                type="text"
                style={{ paddingLeft: 26 }}
                placeholder="Search field path or value (e.g. steel, buildName, cmdrs)..."
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <select style={{ width: 118 }} value={section} onChange={(e) => setSection(e.target.value)}>
              {sections.map((s) => <option key={s} value={s}>{s === "all" ? "All sections" : s}</option>)}
            </select>
            {availabilityFor && (
              <select style={{ width: 112 }} value={availFilter} onChange={(e) => setAvailFilter(e.target.value)} title="Filter by when this field is available">
                <option value="all">Any timing</option>
                <option value="always">Always</option>
                <option value="session">Session</option>
                <option value="event">This event</option>
                <option value="optional">Optional</option>
              </select>
            )}
          </div>
          {onTogglePin && (
            <div className="muted" style={{ fontSize: "0.74rem", marginBottom: "0.4rem" }}>
              Click any row to inspect its full value and format before pinning it to the clickable Insert area.
            </div>
          )}
          <div style={{ maxHeight, overflow: "auto", border: "1px solid var(--border)", borderRadius: 6 }}>
            <table style={{ minWidth: 520 }}>
              <thead>
                <tr>
                  <th style={{ minWidth: 170 }}>Path</th>
                  <th style={{ width: 88 }}>Type</th>
                  <th style={{ minWidth: 120 }}>Value</th>
                  {hasActions && <th style={{ width: onTogglePin && onInsert ? 124 : 70 }}></th>}
                </tr>
              </thead>
              <tbody>
                {filtered.map((e, i) => {
                  const isExpanded = expandedPath === e.path;
                  const activeExpr = isExpanded ? buildExpr(e, draftFilter) : e.insertExpr;
                  const isPinned = Boolean(pinnedExprs?.has(activeExpr));
                  const avail = availabilityFor ? availabilityFor(e.path) : null;
                  return (
                    <React.Fragment key={`${e.path}-${i}`}>
                      <tr
                        className={`data-row ${isExpanded ? "expanded" : ""}`}
                        onClick={() => toggleExpand(e)}
                        style={{ cursor: "pointer" }}
                      >
                        <td>
                          <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
                            {isExpanded ? <ChevronDown size={12} className="muted" /> : <ChevronRight size={12} className="muted" />}
                            <code style={{ fontSize: "0.75rem", color: "var(--info)", whiteSpace: "nowrap" }}>{e.path}</code>
                            {avail && (
                              <span
                                className={`badge ${AVAIL_META[avail].cls}`}
                                style={{ fontSize: "0.62rem", padding: "0.02rem 0.34rem" }}
                                title={AVAIL_META[avail].tip}
                              >
                                {AVAIL_META[avail].label}
                              </span>
                            )}
                          </div>
                        </td>
                        <td><span className="tag">{e.type}</span></td>
                        <td
                          className="muted"
                          style={{ fontSize: "0.77rem", maxWidth: 180, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                          title={e.preview}
                        >
                          {e.preview}
                        </td>
                        {hasActions && (
                          <td onClick={(ev) => ev.stopPropagation()}>
                            <div className="row" style={{ gap: 4, flexWrap: "nowrap", justifyContent: "flex-end" }}>
                              {onTogglePin && (
                                <button
                                  type="button"
                                  className={`sm ${isPinned ? "primary" : ""}`}
                                  title={isPinned ? "Remove from Insert palette" : `Pin to Insert palette (${e.insertExpr})`}
                                  onClick={() =>
                                    onTogglePin({
                                      label: isExpanded && draftLabel.trim() ? draftLabel.trim() : suggestFieldLabel(e.path),
                                      expr: activeExpr,
                                      path: e.path,
                                    })
                                  }
                                >
                                  {isPinned ? <Check size={11} /> : <Pin size={11} />}
                                  {isPinned ? "Pinned" : "Pin"}
                                </button>
                              )}
                              {onInsert && (
                                <button
                                  type="button"
                                  className="sm"
                                  title={`Insert inline at cursor: ${activeExpr}`}
                                  onClick={() => onInsert(activeExpr)}
                                >
                                  <Plus size={11} /> Use
                                </button>
                              )}
                            </div>
                          </td>
                        )}
                      </tr>
                      {isExpanded && (
                        <tr className="data-detail-row">
                          <td colSpan={colSpan} style={{ background: "var(--bg-elev)", padding: "0.65rem 0.75rem" }}>
                            <div style={{ marginBottom: "0.5rem" }}>
                              <div className="muted" style={{ fontSize: "0.72rem", marginBottom: 3 }}>Full Value</div>
                              <pre className="code-box" style={{ maxHeight: 160, fontSize: "0.76rem", whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                                {typeof e.rawValue === "string" ? e.rawValue : JSON.stringify(e.rawValue, null, 2)}
                              </pre>
                            </div>
                            {hasActions && (
                              <div className="row" style={{ gap: "0.5rem", alignItems: "flex-end", marginBottom: "0.45rem" }}>
                                {onTogglePin && (
                                  <label className="field" style={{ flex: 1, marginBottom: 0 }}>
                                    <span>Chip Label</span>
                                    <input
                                      type="text"
                                      value={draftLabel}
                                      onChange={(ev) => setDraftLabel(ev.target.value)}
                                      placeholder={suggestFieldLabel(e.path)}
                                    />
                                  </label>
                                )}
                                <label className="field" style={{ width: 155, marginBottom: 0 }}>
                                  <span>Format Filter</span>
                                  <select value={draftFilter} onChange={(ev) => setDraftFilter(ev.target.value)}>
                                    {FILTER_OPTIONS.map((opt) => (
                                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                                    ))}
                                  </select>
                                </label>
                              </div>
                            )}
                            {avail === "optional" && (
                              <div className="muted" style={{ fontSize: "0.72rem", color: "var(--warn)", marginBottom: "0.35rem" }}>
                                Optional field — may be empty depending on game state. Consider adding a <code>| default:...</code> filter or wrapping in <code>{"{{#if}}"}</code>.
                              </div>
                            )}
                            <div className="row-between" style={{ gap: "0.5rem" }}>
                              <code style={{ fontSize: "0.74rem", color: "var(--accent)", wordBreak: "break-all" }}>{activeExpr}</code>
                              <div className="row" style={{ gap: 6 }}>
                                {onTogglePin && (
                                  <button
                                    type="button"
                                    className={`sm ${isPinned ? "danger" : "primary"}`}
                                    onClick={() =>
                                      onTogglePin({
                                        label: draftLabel.trim() || suggestFieldLabel(e.path),
                                        expr: activeExpr,
                                        path: e.path,
                                      })
                                    }
                                  >
                                    {isPinned ? "Remove from Palette" : <><Pin size={11} /> Add to Insert Palette</>}
                                  </button>
                                )}
                                {onInsert && (
                                  <button type="button" className="sm" onClick={() => onInsert(activeExpr)}>
                                    <Plus size={11} /> Insert Inline Now
                                  </button>
                                )}
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
                {filtered.length === 0 && (
                  <tr><td colSpan={colSpan} className="muted">No matching fields.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
};
