import React, { useEffect, useMemo, useState } from "react";
import { Plus, X } from "lucide-react";
import { ReportTemplate } from "../api";

export const STARTER_PRESETS: Array<{ label: string; description: string; template: Partial<ReportTemplate> }> = [
  {
    label: "Colonisation Build + Shopping List",
    description: "Progress bar, needed materials with closest market & stock badge, top haulers, optional notes.",
    template: {
      name: "Colonisation Build Report",
      severity: "info",
      title: "{{data.project.buildName | default:Build}} — {{data.project.systemName}}",
      body: [
        "`{{progress.percent | progress_bar:16}}` **{{progress.percent | percent}}**",
        "Delivered **{{progress.current | number}}t** / **{{progress.target | number}}t** ({{progress.remaining | number}}t left)",
        "{{#if data.project.notes}}",
        "",
        "> {{data.project.notes}}",
        "{{/if}}",
      ].join("\n"),
      fields: [
        {
          name: "Top Needed Materials & Closest Markets",
          value: [
            "{{#each data.shoppingList | where:ready:false | sort_by:netNeeded:desc | limit:8}}",
            "- **{{commodity}}**: {{netNeeded | number}}t — {{closestMarket.stationName | default:No market}} ({{closestMarket.distance | float:1}} LY) {{#if closestMarket.hasEnough}}✅{{else}}⚠️{{/if}}",
            "{{else}}",
            "All required materials are ready! 🎉",
            "{{/each}}",
          ].join("\n"),
          inline: false,
        },
        {
          name: "Top Haulers",
          value: [
            "{{#each data.stats.cmdrs | sort_by:value:desc | limit:5}}",
            "{{index1}}. **{{key}}** — {{value | number}}t",
            "{{else}}",
            "No deliveries yet.",
            "{{/each}}",
          ].join("\n"),
          inline: true,
        },
        {
          name: "Deliveries",
          value: "**{{data.stats.totalDeliveries | number}}** trips\nType: `{{data.project.buildType}}`",
          inline: true,
        },
      ],
      footer: "ED-Bridge • Raven Colonial",
    },
  },
  {
    label: "Commander Dossier (Inara + EDSM)",
    description: "Combines Inara ranks/squadron/ship with EDSM system population, allegiance, and traffic.",
    template: {
      name: "Commander Dossier",
      severity: "success",
      title: "CMDR {{context.inara.commanderName | default:Unknown}}",
      body: [
        "**Squadron:** {{context.inara.squadron.squadronName | default:Independent}}",
        "**Ship:** {{context.inara.mainShip.shipName | default:Unknown}} (`{{context.inara.mainShip.shipType}}`)",
        "**Power:** {{context.inara.preferredPowerName | default:Unpledged}}",
      ].join("\n"),
      fields: [
        {
          name: "Ranks",
          value: [
            "Combat: **{{context.inara.ranks.combat.title}}**",
            "Trade: **{{context.inara.ranks.trade.title}}**",
            "Explore: **{{context.inara.ranks.exploration.title}}**",
          ].join("\n"),
          inline: true,
        },
        {
          name: "Current System (EDSM)",
          value: [
            "**{{context.edsm.name | default:Unknown}}** ({{context.edsm.information.allegiance}})",
            "Pop: **{{context.edsm.information.population | compact}}**",
            "Traffic (24h): **{{context.edsm.traffic.day | number}}**",
          ].join("\n"),
          inline: true,
        },
      ],
      footer: "ED-Bridge • Inara + EDSM",
    },
  },
  {
    label: "Multi-Source Combined Brief",
    description: "Template starter combining multiple staged sources (sources.<alias>.*) & campaign name.",
    template: {
      name: "Combined Status Brief",
      severity: "info",
      title: "{{campaign.name | default:Campaign}} — Status Brief",
      body: [
        "### Primary Update",
        "**{{progress.label | default:Event}}** — {{timestamp | relative}}",
        "",
        "### Combined Sources",
        "- Add staged sources (`sources.<alias>.*`) or enrichers (`context.<plugin>.*`) on the right and click chips to insert inline.",
      ].join("\n"),
      fields: [],
      footer: "ED-Bridge • Multi-Source",
    },
  },
  {
    label: "Delivery Receipt",
    description: "Compact event-driven receipt showing cargo delivered and total tonnage.",
    template: {
      name: "Delivery Receipt",
      severity: "success",
      title: "Delivery to {{location.name | default:Station}}",
      body: "**{{actor.name | default:CMDR}}** delivered **{{sum(data.Contributions[].Amount) | number}}t** to **{{location.parent_name}}**.",
      fields: [
        { name: "Cargo", value: "{{inventory.items | top_list:8}}", inline: false },
      ],
      footer: "ED-Bridge • Live Delivery",
    },
  },
];

interface CollectionInfo {
  path: string;
  kind: "array" | "map";
  count: number;
  columns: string[];
}

function collectCollections(obj: any, prefix = "", out: CollectionInfo[] = []): CollectionInfo[] {
  if (!obj || typeof obj !== "object") return out;
  if (Array.isArray(obj)) {
    const cols: string[] = [];
    if (obj.length > 0 && typeof obj[0] === "object" && obj[0] !== null) {
      for (const [k, v] of Object.entries(obj[0])) {
        if (v !== null && typeof v === "object" && !Array.isArray(v)) {
          for (const sk of Object.keys(v).slice(0, 6)) cols.push(`${k}.${sk}`);
        } else if (!Array.isArray(v)) {
          cols.push(k);
        }
      }
    }
    if (prefix) out.push({ path: prefix, kind: "array", count: obj.length, columns: cols });
    return out;
  }
  const keys = Object.keys(obj);
  if (prefix && keys.length > 0 && keys.every((k) => typeof obj[k] === "number" || typeof obj[k] === "string")) {
    // Only surface maps of numbers (like cmdrs / commodities) as iterable collections
    if (keys.every((k) => typeof obj[k] === "number")) {
      out.push({ path: prefix, kind: "map", count: keys.length, columns: ["key", "value"] });
    }
  }
  for (const k of keys) {
    const next = prefix ? `${prefix}.${k}` : k;
    if (prefix.split(".").length >= 4) continue;
    collectCollections(obj[k], next, out);
  }
  return out;
}

interface BuilderProps {
  data: any;
  onInsert: (snippet: string) => void;
  onClose: () => void;
}

export const LoopTableBuilder: React.FC<BuilderProps> = ({ data, onInsert, onClose }) => {
  const collections = useMemo(() => collectCollections(data), [data]);
  const [path, setPath] = useState(collections[0]?.path || "data.shoppingList");
  const [style, setStyle] = useState<"bullets" | "table">("bullets");
  const [selectedCols, setSelectedCols] = useState<string[]>([]);
  const [sortBy, setSortBy] = useState("");
  const [sortDir, setSortDir] = useState<"desc" | "asc">("desc");
  const [whereField, setWhereField] = useState("");
  const [whereVal, setWhereVal] = useState("");
  const [limit, setLimit] = useState(8);

  const activeCol = collections.find((c) => c.path === path);

  useEffect(() => {
    if (activeCol) {
      setSelectedCols(activeCol.columns.slice(0, 3));
      setSortBy(activeCol.kind === "map" ? "value" : "");
    }
  }, [path]);

  const snippet = useMemo(() => {
    const pipes: string[] = [path.trim() || "data.items"];
    if (whereField.trim() && whereVal.trim()) pipes.push(`where:${whereField.trim()}:${whereVal.trim()}`);
    if (sortBy.trim()) pipes.push(`sort_by:${sortBy.trim()}:${sortDir}`);
    if (limit > 0) pipes.push(`limit:${limit}`);
    const cols = selectedCols.length > 0 ? selectedCols : activeCol?.kind === "map" ? ["key", "value"] : ["this"];
    const head = `{{#each ${pipes.join(" | ")}}}`;
    if (style === "table") {
      const header = cols.map((c) => c.split(".").pop()!.slice(0, 14).padEnd(14)).join(" ");
      const row = cols.map((c) => `{{${c} | truncate:14 | pad:14}}`).join(" ");
      return `\`\`\`\n${header}\n${"-".repeat(header.length)}\n${head}\n${row}\n{{/each}}\n\`\`\``;
    }
    const row = cols.map((c, i) => (i === 0 ? `**{{${c}}}**` : `{{${c}}}`)).join(" — ");
    return `${head}\n- ${row}\n{{else}}\n_None_\n{{/each}}`;
  }, [path, style, selectedCols, sortBy, sortDir, whereField, whereVal, limit, activeCol]);

  return (
    <div className="block-builder">
      <div className="row-between" style={{ marginBottom: "0.45rem" }}>
        <b style={{ fontSize: "0.8rem" }}>Loop / Table Builder (<code>#each</code>)</b>
        <button type="button" className="sm" onClick={onClose}><X size={12} /></button>
      </div>
      <div className="row" style={{ gap: "0.45rem", marginBottom: "0.45rem" }}>
        <label className="field" style={{ flex: 1.5, marginBottom: 0 }}>
          <span>List or Map Field</span>
          <select value={collections.some((c) => c.path === path) ? path : "__custom__"} onChange={(e) => e.target.value !== "__custom__" && setPath(e.target.value)}>
            {collections.map((c) => (
              <option key={c.path} value={c.path}>{c.path} ({c.kind}, {c.count})</option>
            ))}
            <option value="__custom__">Custom path...</option>
          </select>
        </label>
        <label className="field" style={{ flex: 1, marginBottom: 0 }}>
          <span>Style</span>
          <select value={style} onChange={(e) => setStyle(e.target.value as any)}>
            <option value="bullets">Bullet list</option>
            <option value="table">Aligned table (code block)</option>
          </select>
        </label>
        <label className="field" style={{ width: 72, marginBottom: 0 }}>
          <span>Limit</span>
          <input type="number" min={1} max={100} value={limit} onChange={(e) => setLimit(Number(e.target.value))} />
        </label>
      </div>
      {activeCol && activeCol.columns.length > 0 && (
        <div style={{ marginBottom: "0.45rem" }}>
          <div className="muted" style={{ fontSize: "0.72rem", marginBottom: 3 }}>Columns to show</div>
          <div className="row" style={{ gap: "0.35rem" }}>
            {activeCol.columns.map((c) => (
              <label key={c} className="check" style={{ margin: 0, fontSize: "0.74rem" }}>
                <input
                  type="checkbox"
                  checked={selectedCols.includes(c)}
                  onChange={() => setSelectedCols((prev) => (prev.includes(c) ? prev.filter((x) => x !== c) : [...prev, c]))}
                />
                <code>{c}</code>
              </label>
            ))}
          </div>
        </div>
      )}
      <div className="row" style={{ gap: "0.4rem", marginBottom: "0.45rem" }}>
        <input style={{ flex: 1, fontSize: "0.76rem" }} placeholder="Sort by field (optional)" value={sortBy} onChange={(e) => setSortBy(e.target.value)} />
        <select style={{ width: 82, fontSize: "0.76rem" }} value={sortDir} onChange={(e) => setSortDir(e.target.value as any)}>
          <option value="desc">desc</option>
          <option value="asc">asc</option>
        </select>
        <input style={{ flex: 1, fontSize: "0.76rem" }} placeholder="Filter field (e.g. ready)" value={whereField} onChange={(e) => setWhereField(e.target.value)} />
        <input style={{ width: 88, fontSize: "0.76rem" }} placeholder="= value" value={whereVal} onChange={(e) => setWhereVal(e.target.value)} />
      </div>
      <pre className="code-box" style={{ fontSize: "0.72rem", maxHeight: 110, marginBottom: "0.45rem" }}>{snippet}</pre>
      <button type="button" className="sm primary" onClick={() => { onInsert(snippet); onClose(); }}>
        <Plus size={12} /> Insert at Cursor
      </button>
    </div>
  );
};

export const AggregateBuilder: React.FC<BuilderProps> = ({ data, onInsert, onClose }) => {
  const collections = useMemo(() => collectCollections(data), [data]);
  const [fn, setFn] = useState("sum");
  const [path, setPath] = useState(collections[0] ? `${collections[0].path}[].${collections[0].columns[0] || ""}` : "data.Contributions[].Amount");
  const [fmt, setFmt] = useState("number");
  const [unit, setUnit] = useState("");

  const snippet = `{{${fn}(${path.trim()})${fmt !== "raw" ? ` | ${fmt}` : ""}}}${unit}`;

  return (
    <div className="block-builder">
      <div className="row-between" style={{ marginBottom: "0.45rem" }}>
        <b style={{ fontSize: "0.8rem" }}>Aggregate Helper</b>
        <button type="button" className="sm" onClick={onClose}><X size={12} /></button>
      </div>
      <div className="row" style={{ gap: "0.4rem", marginBottom: "0.45rem" }}>
        <select style={{ width: 92 }} value={fn} onChange={(e) => setFn(e.target.value)}>
          <option value="sum">sum</option>
          <option value="avg">avg</option>
          <option value="min">min</option>
          <option value="max">max</option>
          <option value="count">count</option>
          <option value="join">join</option>
        </select>
        <input style={{ flex: 2 }} value={path} onChange={(e) => setPath(e.target.value)} placeholder="data.shoppingList[].netNeeded" />
        <select style={{ width: 115 }} value={fmt} onChange={(e) => setFmt(e.target.value)}>
          <option value="number">number</option>
          <option value="compact">compact</option>
          <option value="float:1">float:1</option>
          <option value="round">round</option>
          <option value="percent">percent</option>
          <option value="raw">raw</option>
        </select>
        <input style={{ width: 64 }} value={unit} onChange={(e) => setUnit(e.target.value)} placeholder="unit (t)" />
      </div>
      <div className="row-between">
        <code style={{ fontSize: "0.74rem", color: "var(--accent)" }}>{snippet}</code>
        <button type="button" className="sm primary" onClick={() => { onInsert(snippet); onClose(); }}>
          <Plus size={12} /> Insert at Cursor
        </button>
      </div>
    </div>
  );
};

export const IfElseBuilder: React.FC<BuilderProps> = ({ onInsert, onClose }) => {
  const [field, setField] = useState("data.project.notes");
  const [op, setOp] = useState("truthy");
  const [val, setVal] = useState("");
  const [thenText, setThenText] = useState("Yes");
  const [elseText, setElseText] = useState("");

  const cond =
    op === "truthy"
      ? field.trim()
      : op === "falsy"
        ? `not ${field.trim()}`
        : `${field.trim()} ${op} ${val.trim() || "0"}`;
  const snippet = elseText
    ? `{{#if ${cond}}}${thenText}{{else}}${elseText}{{/if}}`
    : `{{#if ${cond}}}\n${thenText}\n{{/if}}`;

  return (
    <div className="block-builder">
      <div className="row-between" style={{ marginBottom: "0.45rem" }}>
        <b style={{ fontSize: "0.8rem" }}>Conditional Builder (<code>#if</code>)</b>
        <button type="button" className="sm" onClick={onClose}><X size={12} /></button>
      </div>
      <div className="row" style={{ gap: "0.4rem", marginBottom: "0.45rem" }}>
        <input style={{ flex: 1.5 }} value={field} onChange={(e) => setField(e.target.value)} placeholder="Field path (e.g. closestMarket.hasEnough)" />
        <select style={{ width: 105 }} value={op} onChange={(e) => setOp(e.target.value)}>
          <option value="truthy">is set / true</option>
          <option value="falsy">is empty / false</option>
          <option value="==">==</option>
          <option value="!=">!=</option>
          <option value=">">&gt;</option>
          <option value="<">&lt;</option>
        </select>
        {op !== "truthy" && op !== "falsy" && (
          <input style={{ width: 90 }} value={val} onChange={(e) => setVal(e.target.value)} placeholder="value" />
        )}
      </div>
      <div className="row" style={{ gap: "0.4rem", marginBottom: "0.45rem" }}>
        <input style={{ flex: 1 }} value={thenText} onChange={(e) => setThenText(e.target.value)} placeholder="Show if true" />
        <input style={{ flex: 1 }} value={elseText} onChange={(e) => setElseText(e.target.value)} placeholder="Show if false (optional)" />
      </div>
      <div className="row-between">
        <code style={{ fontSize: "0.74rem", color: "var(--accent)", wordBreak: "break-all" }}>{snippet}</code>
        <button type="button" className="sm primary" onClick={() => { onInsert(snippet); onClose(); }}>
          <Plus size={12} /> Insert at Cursor
        </button>
      </div>
    </div>
  );
};
