import React, { useMemo, useState } from "react";
import { Copy, Plus, Search } from "lucide-react";

interface FlatEntry {
  path: string;
  section: string;
  type: string;
  preview: string;
  insertExpr: string;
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
      insertExpr: `{{count(${prefix})}}`,
    });
    if (obj.length > 0 && typeof obj[0] === "object" && obj[0] !== null) {
      // Expose wildcard projection paths for lists of objects (e.g. data.Contributions[].Amount)
      for (const [k, v] of Object.entries(obj[0])) {
        const wPath = `${prefix}[].${k}`;
        const isNum = typeof v === "number";
        out.push({
          path: wPath,
          section,
          type: isNum ? "list<number>" : `list<${typeof v}>`,
          preview: obj.slice(0, 3).map((x: any) => x?.[k]).join(", "),
          insertExpr: isNum ? `{{sum(${wPath}) | number}}` : `{{join(${wPath})}}`,
        });
      }
      // Also expose first element explicitly for targeted access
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
    insertExpr: expr,
  });
  return out;
}

interface Props {
  data: any;
  onInsert?: (expr: string) => void;
  title?: string;
}

export const RawDataExplorer: React.FC<Props> = ({ data, onInsert, title }) => {
  const [mode, setMode] = useState<"paths" | "json">("paths");
  const [query, setQuery] = useState("");
  const [section, setSection] = useState<string>("all");
  const [copied, setCopied] = useState(false);

  const entries = useMemo(() => flattenObject(data), [data]);
  const sections = useMemo(() => {
    const s = new Set(entries.map((e) => e.section));
    return ["all", ...Array.from(s)];
  }, [entries]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return entries.filter((e) => {
      if (section !== "all" && e.section !== section) return false;
      if (!q) return true;
      return e.path.toLowerCase().includes(q) || e.preview.toLowerCase().includes(q);
    });
  }, [entries, query, section]);

  const copyJson = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // clipboard unavailable
    }
  };

  if (!data) {
    return <p className="muted">No event data selected.</p>;
  }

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
        <pre className="code-box" style={{ maxHeight: 420 }}>{JSON.stringify(data, null, 2)}</pre>
      ) : (
        <div>
          <div className="row" style={{ marginBottom: "0.5rem" }}>
            <div style={{ position: "relative", flex: 1 }}>
              <Search size={13} style={{ position: "absolute", left: 8, top: 9, color: "var(--muted)" }} />
              <input
                type="text"
                style={{ paddingLeft: 26 }}
                placeholder="Filter by field path or value (e.g. steel, MarketID, cmdrs)..."
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <select style={{ width: 130 }} value={section} onChange={(e) => setSection(e.target.value)}>
              {sections.map((s) => <option key={s} value={s}>{s === "all" ? "All sections" : s}</option>)}
            </select>
          </div>
          <div style={{ maxHeight: 380, overflowY: "auto", border: "1px solid var(--border)", borderRadius: 6 }}>
            <table>
              <thead>
                <tr>
                  <th>Path</th>
                  <th>Type</th>
                  <th>Value</th>
                  {onInsert && <th style={{ width: 70 }}></th>}
                </tr>
              </thead>
              <tbody>
                {filtered.map((e, i) => (
                  <tr key={`${e.path}-${i}`}>
                    <td><code style={{ fontSize: "0.76rem", color: "var(--info)" }}>{e.path}</code></td>
                    <td><span className="tag">{e.type}</span></td>
                    <td className="muted" style={{ fontSize: "0.78rem", maxWidth: 200, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={e.preview}>
                      {e.preview}
                    </td>
                    {onInsert && (
                      <td>
                        <button type="button" className="sm" title={`Insert ${e.insertExpr}`} onClick={() => onInsert(e.insertExpr)}>
                          <Plus size={11} /> Use
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
                {filtered.length === 0 && (
                  <tr><td colSpan={onInsert ? 4 : 3} className="muted">No matching fields.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
};
