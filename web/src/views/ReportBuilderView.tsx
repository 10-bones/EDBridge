import React, { useEffect, useRef, useState } from "react";
import { Plus, Trash2, ArrowUp, ArrowDown, Save, Eye, RefreshCw } from "lucide-react";
import { api, ReportTemplate } from "../api";
import { RawDataExplorer } from "../components/RawDataExplorer";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

const EMPTY_TEMPLATE: ReportTemplate = {
  template_id: "",
  name: "",
  description: "",
  target_type: "",
  title: "{{progress.label | default:Update}}",
  body: "Delivered **{{inventory.total | number}}t** by **{{actor.name | default:Unknown}}**.",
  fields: [
    { name: "Progress", value: "`{{progress.percent | progress_bar:12}}` **{{progress.percent | percent}}**", inline: false },
    { name: "Remaining", value: "{{progress.remaining | number}}t", inline: true },
  ],
  footer: "ED-Bridge",
  url: "",
  severity: "info",
  color: null,
  post_mode: "create",
  update_key: "",
  batch_mode: "latest",
  item_template: "- **{{progress.label}}**: {{progress.percent | percent}}",
};

const QUICK_PILLS = [
  { label: "Actor Name", expr: "{{actor.name}}" },
  { label: "Location", expr: "{{location.name}}" },
  { label: "Parent System", expr: "{{location.parent_name}}" },
  { label: "Progress %", expr: "{{progress.percent | percent}}" },
  { label: "Progress Bar", expr: "`{{progress.percent | progress_bar:12}}`" },
  { label: "Delivered", expr: "{{progress.current | number}}t" },
  { label: "Remaining", expr: "{{progress.remaining | number}}t" },
  { label: "Target Total", expr: "{{progress.target | number}}t" },
  { label: "Inventory List", expr: "{{inventory.items | top_list:6}}" },
  { label: "Batch Sum", expr: "{{aggregates.inventory_sum | number}}t" },
  { label: "Event Count", expr: "{{aggregates.count}}" },
  { label: "Relative Time", expr: "{{timestamp | relative}}" },
];

const SEV_COLOR: Record<string, string> = {
  info: "#58a6ff",
  success: "#3fb950",
  warning: "#d29922",
  error: "#f85149",
};

export const ReportBuilderView: React.FC<Props> = ({ notify }) => {
  const [templates, setTemplates] = useState<Record<string, ReportTemplate>>({});
  const [types, setTypes] = useState<any[]>([]);
  const [samples, setSamples] = useState<Record<string, any[]>>({});
  const [fetchedEvents, setFetchedEvents] = useState<Record<string, any>>({});
  const [targets, setTargets] = useState<any[]>([]);
  const [draft, setDraft] = useState<ReportTemplate>({ ...EMPTY_TEMPLATE, template_id: "new_report" });
  const [selectedSampleKey, setSelectedSampleKey] = useState<string>("");
  const [preview, setPreview] = useState<any>(null);
  const [previewTab, setPreviewTab] = useState<"discord" | "raw" | "plain" | "input">("discord");
  const [customJson, setCustomJson] = useState<string>("");
  const [customJsonError, setCustomJsonError] = useState<string>("");
  const activeFieldRef = useRef<{ target: "title" | "body" | "footer" | number }>({ target: "body" });

  const load = async () => {
    try {
      const [sc, sm, tg] = await Promise.all([
        api("/api/v1/schemas"),
        api("/api/v1/samples"),
        api("/api/v1/targets").catch(() => ({ targets: [] })),
      ]);
      setTemplates(sc.templates || {});
      const tlist = (sc.type_catalog?.types || []).filter((t: any) => t.sample);
      setTypes(tlist);
      setSamples(sm.samples || {});
      setTargets((tg.targets || []).filter((t: any) => t.enabled && String(t.plugin).startsWith("raven_colonial.")));
      if (!selectedSampleKey && tlist.length > 0) {
        setSelectedSampleKey(`type:${tlist[0].type_id}`);
      }
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const fetchTargetLive = async (targetId: string) => {
    try {
      notify(`Fetching live data from ${targetId}...`);
      const res = await api(`/api/v1/targets/${encodeURIComponent(targetId)}/poll`, { method: "POST" });
      const evs: any[] = res.events || [];
      if (evs.length === 0) {
        notify(`No events returned from ${targetId}`, true);
        return;
      }
      const next: Record<string, any> = { ...fetchedEvents };
      let firstKey = "";
      for (const ev of evs) {
        const label = ev.data?.project?.buildName || ev.data?.buildId || ev.event_type;
        const key = `${targetId}:${label}`;
        next[key] = ev;
        if (!firstKey) firstKey = `fetched:${key}`;
      }
      setFetchedEvents(next);
      setSelectedSampleKey(firstKey);
      notify(`Loaded ${evs.length} live event(s) from ${targetId}`);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const currentSampleEvent = () => {
    if (selectedSampleKey === "custom") {
      try {
        return JSON.parse(customJson);
      } catch {
        return null;
      }
    }
    if (selectedSampleKey.startsWith("fetched:")) {
      return fetchedEvents[selectedSampleKey.slice(8)] || null;
    }
    if (selectedSampleKey.startsWith("live:")) {
      const k = selectedSampleKey.slice(5);
      const list = samples[k] || [];
      return list[list.length - 1] || null;
    }
    if (selectedSampleKey.startsWith("type:")) {
      const k = selectedSampleKey.slice(5);
      const found = types.find((t) => t.type_id === k);
      return found?.sample || null;
    }
    return null;
  };

  const runPreview = async () => {
    const ev = currentSampleEvent();
    if (!ev) return;
    try {
      const res = await api("/api/v1/templates/preview", {
        method: "POST",
        body: JSON.stringify({ template: draft, events: [ev] }),
      });
      setPreview(res.previews?.[0] || null);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    const t = setTimeout(runPreview, 200);
    return () => clearTimeout(t);
  }, [draft, selectedSampleKey, customJson]);

  const insertSnippet = (snippet: string) => {
    const tgt = activeFieldRef.current.target;
    if (tgt === "title") setDraft((d) => ({ ...d, title: d.title + snippet }));
    else if (tgt === "body") setDraft((d) => ({ ...d, body: d.body + snippet }));
    else if (tgt === "footer") setDraft((d) => ({ ...d, footer: d.footer + snippet }));
    else if (typeof tgt === "number") {
      setDraft((d) => {
        const fields = [...d.fields];
        if (fields[tgt]) fields[tgt] = { ...fields[tgt], value: fields[tgt].value + snippet };
        return { ...d, fields };
      });
    }
  };

  const addField = () =>
    setDraft((d) => ({ ...d, fields: [...d.fields, { name: "Field", value: "", inline: false }] }));

  const moveField = (idx: number, dir: -1 | 1) =>
    setDraft((d) => {
      const next = idx + dir;
      if (next < 0 || next >= d.fields.length) return d;
      const fields = [...d.fields];
      [fields[idx], fields[next]] = [fields[next], fields[idx]];
      return { ...d, fields };
    });

  const removeField = (idx: number) =>
    setDraft((d) => ({ ...d, fields: d.fields.filter((_, i) => i !== idx) }));

  const save = async () => {
    const id = draft.template_id.trim().replace(/\s+/g, "_");
    if (!id) return notify("Template ID is required", true);
    try {
      await api(`/api/v1/templates/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({ ...draft, template_id: id }),
      });
      notify(`Saved template '${id}'`);
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const remove = async (id: string) => {
    try {
      await api(`/api/v1/templates/${encodeURIComponent(id)}`, { method: "DELETE" });
      notify(`Deleted template '${id}'`);
      setDraft({ ...EMPTY_TEMPLATE, template_id: "new_report" });
      load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const embedColor =
    draft.color !== null ? `#${draft.color.toString(16).padStart(6, "0")}` : SEV_COLOR[draft.severity] || "#58a6ff";

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>Report & Post Builder</h1>
          <p>Design portable CommonMark post templates mapped from Core Traits or live event fields.</p>
        </div>
        <div className="row">
          <select
            style={{ width: 200 }}
            value={templates[draft.template_id] ? draft.template_id : ""}
            onChange={(e) => {
              const id = e.target.value;
              if (id && templates[id]) setDraft({ ...EMPTY_TEMPLATE, ...templates[id], template_id: id });
            }}
          >
            <option value="">-- Load saved template --</option>
            {Object.keys(templates).map((id) => (
              <option key={id} value={id}>{templates[id].name || id}</option>
            ))}
          </select>
          <button onClick={() => setDraft({ ...EMPTY_TEMPLATE, template_id: `report_${Date.now().toString().slice(-4)}` })}>
            <Plus size={14} /> New
          </button>
          <button className="primary" onClick={save}><Save size={14} /> Save Template</button>
          {templates[draft.template_id] && (
            <button className="danger" onClick={() => remove(draft.template_id)}><Trash2 size={14} /></button>
          )}
        </div>
      </div>

      <div className="split">
        <div>
          <div className="card">
            <h2>Template Identity</h2>
            <div className="row">
              <label className="field" style={{ flex: 1 }}>
                <span>Template ID *</span>
                <input value={draft.template_id} onChange={(e) => setDraft({ ...draft, template_id: e.target.value })} />
              </label>
              <label className="field" style={{ flex: 1 }}>
                <span>Display Name</span>
                <input value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} placeholder="My Delivery Card" />
              </label>
              <label className="field" style={{ width: 130 }}>
                <span>Severity</span>
                <select value={draft.severity} onChange={(e) => setDraft({ ...draft, severity: e.target.value as any })}>
                  <option value="info">Info</option>
                  <option value="success">Success</option>
                  <option value="warning">Warning</option>
                  <option value="error">Error</option>
                </select>
              </label>
            </div>
            <div className="row">
              <label className="field" style={{ flex: 1 }}>
                <span>Post Mode</span>
                <select value={draft.post_mode} onChange={(e) => setDraft({ ...draft, post_mode: e.target.value as any })}>
                  <option value="create">Create new message</option>
                  <option value="update_or_create">Update existing message (PATCH)</option>
                </select>
              </label>
              <label className="field" style={{ flex: 1 }}>
                <span>Update Key (for PATCH)</span>
                <input value={draft.update_key} onChange={(e) => setDraft({ ...draft, update_key: e.target.value })} placeholder="status:{{data.buildId}}" />
              </label>
              <label className="field" style={{ flex: 1 }}>
                <span>Batch Mode</span>
                <select value={draft.batch_mode} onChange={(e) => setDraft({ ...draft, batch_mode: e.target.value as any })}>
                  <option value="latest">Latest + Aggregates</option>
                  <option value="per_event">One post per event</option>
                  <option value="summary_list">Summary list</option>
                </select>
              </label>
            </div>
          </div>

          <div className="card">
            <h2>
              <span>Insert Field / Markup</span>
              <span className="muted" style={{ fontSize: "0.74rem", fontWeight: 400 }}>Click any chip to insert into focused input</span>
            </h2>
            <div className="row" style={{ gap: "0.35rem" }}>
              {QUICK_PILLS.map((p) => (
                <button key={p.label} type="button" className="pill" onClick={() => insertSnippet(p.expr)}>
                  {p.label}
                </button>
              ))}
            </div>
          </div>

          <div className="card">
            <h2>Card Content (CommonMark)</h2>
            <label className="field">
              <span>Title *</span>
              <input
                value={draft.title}
                onFocus={() => (activeFieldRef.current.target = "title")}
                onChange={(e) => setDraft({ ...draft, title: e.target.value })}
              />
            </label>

            <label className="field">
              <span>Description / Body</span>
              <div className="toolbar-md">
                <button type="button" className="sm" onClick={() => insertSnippet("**bold**")}><b>B</b></button>
                <button type="button" className="sm" onClick={() => insertSnippet("*italic*")}><i>I</i></button>
                <button type="button" className="sm" onClick={() => insertSnippet("~~strike~~")}><s>S</s></button>
                <button type="button" className="sm" onClick={() => insertSnippet("`code`")}>Code</button>
                <button type="button" className="sm" onClick={() => insertSnippet("[label](https://)")}>Link</button>
                <button type="button" className="sm" onClick={() => insertSnippet("\n- item")}>List</button>
                <button type="button" className="sm" onClick={() => insertSnippet("||spoiler||")}>Spoiler</button>
              </div>
              <textarea
                value={draft.body}
                onFocus={() => (activeFieldRef.current.target = "body")}
                onChange={(e) => setDraft({ ...draft, body: e.target.value })}
              />
            </label>

            <div className="row-between" style={{ marginBottom: "0.5rem" }}>
              <h3 style={{ margin: 0 }}>Fields ({draft.fields.length})</h3>
              <button type="button" className="sm" onClick={addField}><Plus size={12} /> Add Field</button>
            </div>
            {draft.fields.map((f, idx) => (
              <div className="field-row" key={idx}>
                <div className="row-between" style={{ marginBottom: "0.35rem" }}>
                  <input
                    style={{ flex: 1 }}
                    placeholder="Field name"
                    value={f.name}
                    onChange={(e) => {
                      const fields = [...draft.fields];
                      fields[idx] = { ...f, name: e.target.value };
                      setDraft({ ...draft, fields });
                    }}
                  />
                  <label className="check" style={{ margin: 0 }}>
                    <input
                      type="checkbox"
                      checked={f.inline}
                      onChange={(e) => {
                        const fields = [...draft.fields];
                        fields[idx] = { ...f, inline: e.target.checked };
                        setDraft({ ...draft, fields });
                      }}
                    />
                    Inline
                  </label>
                  <button type="button" className="sm" onClick={() => moveField(idx, -1)}><ArrowUp size={12} /></button>
                  <button type="button" className="sm" onClick={() => moveField(idx, 1)}><ArrowDown size={12} /></button>
                  <button type="button" className="sm danger" onClick={() => removeField(idx)}><Trash2 size={12} /></button>
                </div>
                <textarea
                  style={{ minHeight: 52 }}
                  placeholder="Field value (CommonMark + {{path}})"
                  value={f.value}
                  onFocus={() => (activeFieldRef.current.target = idx)}
                  onChange={(e) => {
                    const fields = [...draft.fields];
                    fields[idx] = { ...f, value: e.target.value };
                    setDraft({ ...draft, fields });
                  }}
                />
              </div>
            ))}

            <label className="field" style={{ marginTop: "0.75rem" }}>
              <span>Footer</span>
              <input
                value={draft.footer}
                onFocus={() => (activeFieldRef.current.target = "footer")}
                onChange={(e) => setDraft({ ...draft, footer: e.target.value })}
              />
            </label>
          </div>
        </div>

        <div style={{ position: "sticky", top: "1rem" }}>
          <div className="card">
            <h2>
              <span><Eye size={14} style={{ verticalAlign: "middle" }} /> Live Preview</span>
              <div className="row">
                <select
                  style={{ width: 200 }}
                  value={selectedSampleKey}
                  onChange={(e) => {
                    const v = e.target.value;
                    if (v.startsWith("poll:")) {
                      fetchTargetLive(v.slice(5));
                      return;
                    }
                    if (v === "custom" && !customJson) {
                      const cur = currentSampleEvent();
                      setCustomJson(JSON.stringify(cur || { event_type: "custom.test", source_id: "manual", traits: {}, data: {} }, null, 2));
                    }
                    setSelectedSampleKey(v);
                  }}
                >
                  {Object.keys(fetchedEvents).length > 0 && (
                    <optgroup label="Fetched Live Builds">
                      {Object.keys(fetchedEvents).map((k) => (
                        <option key={k} value={`fetched:${k}`}>{k}</option>
                      ))}
                    </optgroup>
                  )}
                  {targets.length > 0 && (
                    <optgroup label="Fetch Live From Target...">
                      {targets.map((t) => (
                        <option key={t.target_id} value={`poll:${t.target_id}`}>Pull: {t.target_id}</option>
                      ))}
                    </optgroup>
                  )}
                  <optgroup label="Documented Plugin Samples">
                    {types.map((t) => (
                      <option key={t.type_id} value={`type:${t.type_id}`}>{t.type_id}</option>
                    ))}
                  </optgroup>
                  {Object.keys(samples).length > 0 && (
                    <optgroup label="Live Captured Events">
                      {Object.keys(samples).map((k) => (
                        <option key={k} value={`live:${k}`}>{k} ({samples[k].length})</option>
                      ))}
                    </optgroup>
                  )}
                  <option value="custom">Paste Custom JSON...</option>
                </select>
                <button type="button" className="sm" title="Refresh live samples" onClick={load}><RefreshCw size={12} /></button>
              </div>
            </h2>

            {selectedSampleKey === "custom" && (
              <div style={{ marginBottom: "0.75rem" }}>
                <textarea
                  style={{ minHeight: 140, fontFamily: "ui-monospace, Consolas, monospace", fontSize: "0.78rem" }}
                  value={customJson}
                  onChange={(e) => {
                    setCustomJson(e.target.value);
                    try {
                      JSON.parse(e.target.value);
                      setCustomJsonError("");
                    } catch (err: any) {
                      setCustomJsonError(err.message);
                    }
                  }}
                  placeholder='{"event_type": "ed.journal.Docked", "source_id": "test", "traits": {}, "data": {}}'
                />
                {customJsonError && <div className="muted" style={{ color: "var(--err)", fontSize: "0.76rem" }}>{customJsonError}</div>}
              </div>
            )}

            <div className="tabs">
              <button className={`tab sm ${previewTab === "discord" ? "active" : ""}`} onClick={() => setPreviewTab("discord")}>Discord Card</button>
              <button className={`tab sm ${previewTab === "raw" ? "active" : ""}`} onClick={() => setPreviewTab("raw")}>Discord Raw</button>
              <button className={`tab sm ${previewTab === "plain" ? "active" : ""}`} onClick={() => setPreviewTab("plain")}>Plain Text</button>
              <button className={`tab sm ${previewTab === "input" ? "active" : ""}`} onClick={() => setPreviewTab("input")}>Input Raw Data</button>
            </div>

            {previewTab === "input" ? (
              <RawDataExplorer data={currentSampleEvent()} onInsert={insertSnippet} />
            ) : !preview ? (
              <p className="muted">Select a sample event (or paste valid JSON) to preview.</p>
            ) : previewTab === "discord" ? (
              <div className="discord-embed" style={{ borderLeftColor: embedColor }}>
                <div className="discord-embed-title">{preview.html.title}</div>
                {preview.html.description && (
                  <div className="discord-embed-desc" dangerouslySetInnerHTML={{ __html: preview.html.description }} />
                )}
                {preview.html.fields?.length > 0 && (
                  <div className="discord-embed-fields">
                    {preview.html.fields.map((f: any, i: number) => (
                      <div key={i} className={`discord-field ${f.inline ? "inline" : ""}`}>
                        <div className="discord-field-name">{f.name}</div>
                        <div className="discord-field-val" dangerouslySetInnerHTML={{ __html: f.value_html }} />
                      </div>
                    ))}
                  </div>
                )}
                {preview.html.footer && <div className="discord-embed-footer">{preview.html.footer}</div>}
              </div>
            ) : previewTab === "raw" ? (
              <pre className="code-box">{JSON.stringify(preview.discord, null, 2)}</pre>
            ) : (
              <pre className="code-box">{preview.plain}</pre>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
