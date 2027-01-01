import type { ReportTemplate } from "../../api";

export interface PinnedChip {
  label: string;
  expr: string;
  path?: string;
}

export interface TemplateRef {
  path: string;
  hasDefault: boolean;
}

export const STORAGE_KEY = "edbridge_pinned_fields_v1";

export const EMPTY_TEMPLATE: ReportTemplate = {
  template_id: "",
  name: "",
  description: "",
  target_type: "",
  target_destination: "",
  title: "{{progress.label | default:Update}}",
  body: "Delivered **{{inventory.total | number}}t** by **{{actor.name | default:Unknown}}**.",
  fields: [
    {
      name: "Progress",
      value: "`{{progress.percent | progress_bar:12}}` **{{progress.percent | percent}}**",
      inline: false,
    },
    { name: "Remaining", value: "{{progress.remaining | number}}t", inline: true },
  ],
  actions: [],
  footer: "ED-Bridge",
  url: "",
  severity: "info",
  color: null,
  post_mode: "create",
  update_key: "",
  batch_mode: "latest",
  item_template: "- **{{progress.label}}**: {{progress.percent | percent}}",
};

export const DEFAULT_CHIPS: PinnedChip[] = [
  { label: "Actor Name", expr: "{{actor.name}}", path: "actor.name" },
  { label: "Location", expr: "{{location.name}}", path: "location.name" },
  { label: "Parent System", expr: "{{location.parent_name}}", path: "location.parent_name" },
  { label: "Progress %", expr: "{{progress.percent | percent}}", path: "progress.percent" },
  {
    label: "Progress Bar",
    expr: "`{{progress.percent | progress_bar:12}}`",
    path: "progress.percent",
  },
  { label: "Delivered", expr: "{{progress.current | number}}t", path: "progress.current" },
  { label: "Remaining", expr: "{{progress.remaining | number}}t", path: "progress.remaining" },
  { label: "Target Total", expr: "{{progress.target | number}}t", path: "progress.target" },
  {
    label: "Inventory List",
    expr: "{{inventory.items | top_list:6}}",
    path: "inventory.items",
  },
  { label: "Relative Time", expr: "{{timestamp | relative}}", path: "timestamp" },
];

export const SEV_COLOR: Record<string, string> = {
  info: "#58a6ff",
  success: "#3fb950",
  warning: "#d29922",
  error: "#f85149",
};

export const DISCORD_BTN_BG: Record<string, string> = {
  primary: "#5865f2",
  secondary: "#4e5058",
  success: "#248046",
  danger: "#da373c",
  link: "#4e5058",
};

export const BUILTIN_TEMPLATE_VARS = new Set([
  "items_rendered",
  "count",
  "aggregates",
  "events",
  "route_id",
  "window_start",
  "window_end",
]);

export function loadPinnedChips(): PinnedChip[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_CHIPS;
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.filter(
        (c) => c && typeof c.label === "string" && typeof c.expr === "string",
      );
    }
  } catch {
    // ignore storage errors
  }
  return DEFAULT_CHIPS;
}

export function resolvePath(obj: any, path: string): any {
  if (!obj || !path) return undefined;
  const ctx = { ...obj, ...(obj.traits || {}) };
  const parts = path.replace(/\[(\d+)\]/g, ".$1").split(".").filter(Boolean);
  let cur: any = ctx;
  for (const part of parts) {
    if (cur === null || cur === undefined) return undefined;
    if (part.endsWith("[]")) {
      cur = cur[part.slice(0, -2)];
      if (!Array.isArray(cur)) return undefined;
      continue;
    }
    if (Array.isArray(cur)) {
      if (/^\d+$/.test(part)) cur = cur[Number(part)];
      else cur = cur.map((x) => x?.[part]).filter((x) => x !== undefined);
    } else {
      cur = cur[part];
    }
  }
  return cur;
}

export function previewChipValue(ev: any, chip: PinnedChip): string {
  if (!ev) return "";
  const m = chip.expr.match(/\{\{\s*(.+?)\s*\}\}/);
  const inner = m ? m[1] : "";
  const head = inner.split("|")[0].trim();
  const fnMatch = head.match(/^(sum|count|join|first|last)\((.+)\)$/);
  let val: any;
  if (fnMatch) {
    const [, fn, arg] = fnMatch;
    const p = arg.split(",")[0].trim();
    const resolved = resolvePath(ev, p);
    if (fn === "count") {
      val = Array.isArray(resolved)
        ? resolved.length
        : resolved && typeof resolved === "object"
          ? Object.keys(resolved).length
          : 0;
    } else if (fn === "sum" && Array.isArray(resolved)) {
      val = resolved.reduce((a, b) => a + (Number(b) || 0), 0);
    } else if (fn === "first" && Array.isArray(resolved)) {
      val = resolved[0];
    } else if (fn === "last" && Array.isArray(resolved)) {
      val = resolved[resolved.length - 1];
    } else if (fn === "join" && Array.isArray(resolved)) {
      val = resolved.slice(0, 3).join(", ");
    }
  } else {
    val = resolvePath(ev, chip.path || head);
  }
  if (val === null || val === undefined || val === "") return "";
  if (typeof val === "number") return Number.isInteger(val) ? val.toLocaleString() : val.toFixed(1);
  if (Array.isArray(val)) return `[${val.length} items]`;
  if (typeof val === "object") return `{${Object.keys(val).length} keys}`;
  return String(val).slice(0, 28);
}

export function synthesizeSample(td: any): any {
  if (td?.sample) return td.sample;
  const traitStubs: Record<string, any> = {
    actor: { id: "actor-1", name: "Example Actor", kind: "user" },
    location: { id: "loc-1", name: "Example Location", parent_name: "Parent" },
    quantity: { key: "units", label: "Units", value: 100, unit: "u" },
    inventory: {
      total: 100,
      unit: "u",
      items: [{ key: "item", label: "Item", value: 100, unit: "u" }],
    },
    progress: {
      label: "Milestone",
      current: 50,
      target: 100,
      remaining: 50,
      percent: 50,
      completed: false,
      unit: "u",
    },
    status: { state: "active", message: "OK" },
    tick: { kind: "scheduled", period: "daily", occurred_at: new Date().toISOString() },
  };
  const traits: Record<string, any> = {};
  for (const tr of td?.traits || []) {
    if (traitStubs[tr]) traits[tr] = traitStubs[tr];
  }
  return {
    event_type: td?.type_id || "custom.event",
    source_id: td?.plugin_id || "plugin",
    timestamp: new Date().toISOString(),
    traits,
    data: {},
  };
}

export function extractTemplateRefs(tpl: ReportTemplate): TemplateRef[] {
  const texts = [
    tpl.title,
    tpl.body,
    tpl.footer,
    tpl.url,
    tpl.batch_mode === "summary_list" ? tpl.item_template : "",
    ...tpl.fields.flatMap((f) => [f.name, f.value]),
    ...(tpl.actions || []).flatMap((a) => [a.label, a.ref]),
  ];
  const seen = new Map<string, boolean>();
  const tokenRe = /\{\{\s*(.+?)\s*\}\}/g;

  for (const raw of texts) {
    if (!raw) continue;
    let eachDepth = 0;
    let m: RegExpExecArray | null;
    tokenRe.lastIndex = 0;
    while ((m = tokenRe.exec(raw)) !== null) {
      const expr = m[1].trim();
      if (!expr) continue;
      if (expr.startsWith("#each ")) {
        const p = expr.slice(6).trim().split(/\s+/)[0];
        if (eachDepth === 0 && p && !BUILTIN_TEMPLATE_VARS.has(p.split(".")[0])) {
          seen.set(p, seen.get(p) || false);
        }
        eachDepth += 1;
        continue;
      }
      if (expr === "/each") {
        eachDepth = Math.max(0, eachDepth - 1);
        continue;
      }
      if (expr === "else" || expr === "/if") continue;
      if (eachDepth > 0) continue;

      if (expr.startsWith("#if ")) {
        const cond = expr.slice(4).trim();
        const lhs = cond.split(/\s*(?:==|!=|>=|<=|>|<)\s*/)[0]?.trim() || "";
        if (lhs && !/^["'\d]/.test(lhs) && !BUILTIN_TEMPLATE_VARS.has(lhs.split(".")[0])) {
          seen.set(lhs, true); // guarded by #if, so treat as safely optional
        }
        continue;
      }

      const parts = expr.split("|");
      const head = parts[0].trim();
      const hasDefault = parts.slice(1).some((f) => f.trim().startsWith("default:"));
      const fnMatch = head.match(/^(?:sum|count|avg|min|max|join|first|last)\((.+)\)$/);
      const path = (fnMatch ? fnMatch[1].split(",")[0] : head).trim();
      if (!path || /^["'\d]/.test(path) || BUILTIN_TEMPLATE_VARS.has(path.split(".")[0])) continue;
      seen.set(path, Boolean(seen.get(path) || hasDefault));
    }
  }
  return Array.from(seen.entries()).map(([path, hasDefault]) => ({ path, hasDefault }));
}

export function slotLabel(slot: string): string {
  if (slot === "title") return "Title";
  if (slot === "body") return "Body";
  if (slot === "footer") return "Footer";
  if (slot === "item_template") return "Item Template";
  if (slot.startsWith("field_name:")) return `Field ${Number(slot.slice(11)) + 1} Name`;
  if (slot.startsWith("field_value:")) return `Field ${Number(slot.slice(12)) + 1} Value`;
  if (slot.startsWith("action_label:")) return `Action ${Number(slot.slice(13)) + 1} Label`;
  if (slot.startsWith("action_ref:")) return `Action ${Number(slot.slice(11)) + 1} Target`;
  return "Body";
}

export function safeExternalUrl(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^https?:\/\/|^mailto:/i.test(trimmed)) return null;
  return trimmed;
}

export function safeHttpUrl(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!/^https?:\/\//i.test(trimmed)) return null;
  return trimmed;
}

export function isMultilineSlot(slot: string): boolean {
  return slot === "body" || slot === "item_template" || slot.startsWith("field_value:");
}
