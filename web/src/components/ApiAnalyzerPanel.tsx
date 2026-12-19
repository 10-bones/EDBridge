import React, { useState } from "react";
import { Plus, Search, CheckCircle, AlertTriangle, Globe } from "lucide-react";
import { api } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  onAdded: () => void;
}

export const ApiAnalyzerPanel: React.FC<Props> = ({ notify, onAdded }) => {
  const [url, setUrl] = useState("");
  const [authHeader, setAuthHeader] = useState("Authorization");
  const [token, setToken] = useState("");
  const [showAuth, setShowAuth] = useState(false);
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState<any>(null);
  const [customIds, setCustomIds] = useState<Record<number, string>>({});

  const analyze = async (targetUrl?: string) => {
    const u = (targetUrl ?? url).trim();
    if (!u) return notify("Enter a URL to analyze", true);
    if (targetUrl) setUrl(targetUrl);
    setLoading(true);
    try {
      const res = await api("/api/v1/targets/analyze", {
        method: "POST",
        body: JSON.stringify({
          url: u,
          auth_header: showAuth ? authHeader : "",
          token: showAuth ? token : "",
        }),
      });
      setReport(res);
      const ids: Record<number, string> = {};
      (res.suggestions || []).forEach((s: any, idx: number) => {
        ids[idx] = s.suggested_id || `custom_${idx + 1}`;
      });
      setCustomIds(ids);
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  const addSuggestion = async (s: any, idx: number) => {
    const id = (customIds[idx] || s.suggested_id || "").trim().replace(/\s+/g, "_");
    if (!id) return notify("ID is required", true);
    const section = s.kind === "destination" ? "destinations" : "targets";
    try {
      await api(`/api/v1/config/${section}/${encodeURIComponent(id)}`, {
        method: "PUT",
        body: JSON.stringify({
          plugin: s.type,
          enabled: true,
          settings: s.suggested_settings || {},
        }),
      });
      notify(`Added ${s.kind === "destination" ? "target" : "data source"} '${id}' (${s.type})`);
      onAdded();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  return (
    <div className="card">
      <div className="row-between" style={{ marginBottom: "0.45rem" }}>
        <div>
          <h2 style={{ margin: 0, display: "flex", alignItems: "center", gap: 6 }}>
            <Globe size={16} color="var(--accent)" /> Analyze Custom API or Service URL
          </h2>
          <p className="muted" style={{ margin: "0.2rem 0 0", fontSize: "0.8rem" }}>
            Paste any API endpoint, OpenAPI host, game service, or webhook URL to inspect available endpoints &amp; JSON fields and add it in one click.
          </p>
        </div>
        <button type="button" className="sm" onClick={() => setShowAuth((v) => !v)}>
          {showAuth ? "Hide Auth Header" : "+ Auth Header"}
        </button>
      </div>

      <div className="row" style={{ gap: 8, alignItems: "stretch" }}>
        <input
          style={{ flex: 1 }}
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && analyze()}
          placeholder="https://api.example.com/v1/status  or  https://ravencolonial.com/api/project/..."
        />
        <button type="button" className="primary" disabled={loading} onClick={() => analyze()}>
          <Search size={14} /> {loading ? "Analyzing..." : "Analyze API"}
        </button>
      </div>

      {showAuth && (
        <div className="grid-2" style={{ marginTop: "0.55rem", marginBottom: 0 }}>
          <div className="field" style={{ marginBottom: 0 }}>
            <label>Auth Header Name</label>
            <input value={authHeader} onChange={(e) => setAuthHeader(e.target.value)} placeholder="Authorization or X-API-Key" />
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label>API Key / Bearer Token</label>
            <input type="password" value={token} onChange={(e) => setToken(e.target.value)} placeholder="Optional secret token" />
          </div>
        </div>
      )}

      {report && (
        <div style={{ marginTop: "0.85rem", paddingTop: "0.75rem", borderTop: "1px solid var(--border)" }}>
          <div className="row" style={{ gap: 8, flexWrap: "wrap", marginBottom: "0.65rem" }}>
            {report.reachable ? (
              <span className="badge b-ok"><CheckCircle size={11} /> Reachable (HTTP {report.status})</span>
            ) : (
              <span className="badge b-err"><AlertTriangle size={11} /> Unreachable</span>
            )}
            {report.content_type && <span className="tag">{report.content_type.split(";")[0]}</span>}
            {report.auth_required && <span className="badge b-warn">Auth required</span>}
            {report.openapi && (
              <span className="badge b-ok">
                OpenAPI {report.openapi.spec_version} ({report.openapi.endpoint_count} endpoints)
              </span>
            )}
            {report.json_fields?.length > 0 && (
              <span className="badge b-ok">{report.json_fields.length} JSON field(s)</span>
            )}
            {Object.entries(report.rate_limits || {}).map(([k, v]) => (
              <span key={k} className="tag">{k}: {String(v)}</span>
            ))}
          </div>

          {report.error && (
            <div className="warn-box" style={{ marginBottom: "0.65rem" }}>{report.error}</div>
          )}

          {(report.suggestions || []).length > 0 && (
            <div style={{ marginBottom: "0.75rem" }}>
              <h3 style={{ margin: "0 0 0.4rem", fontSize: "0.82rem", textTransform: "uppercase", color: "var(--muted)" }}>
                Suggested Configuration
              </h3>
              {report.suggestions.map((s: any, idx: number) => (
                <div key={idx} className="field-row" style={{ marginBottom: "0.45rem" }}>
                  <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                    <div>
                      <div className="row" style={{ gap: 6 }}>
                        <b>{s.label}</b>
                        <span className="tag">{s.type}</span>
                        <span className={`badge ${s.confidence === "high" ? "b-ok" : ""}`}>
                          {s.kind === "destination" ? "Target (Output)" : "Data Source (Input)"}
                        </span>
                      </div>
                      <div className="muted" style={{ fontSize: "0.76rem", marginTop: 2 }}>{s.reason}</div>
                    </div>
                    <div className="row" style={{ gap: 6 }}>
                      <input
                        style={{ width: 150, padding: "0.28rem 0.45rem", fontSize: "0.8rem" }}
                        value={customIds[idx] ?? s.suggested_id ?? ""}
                        onChange={(e) => setCustomIds((prev) => ({ ...prev, [idx]: e.target.value }))}
                        placeholder="id"
                      />
                      <button type="button" className="primary sm" onClick={() => addSuggestion(s, idx)}>
                        <Plus size={12} /> Add
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}

          {report.openapi?.endpoints?.length > 0 && (
            <div style={{ marginBottom: "0.75rem" }}>
              <h3 style={{ margin: "0 0 0.35rem", fontSize: "0.82rem", textTransform: "uppercase", color: "var(--muted)" }}>
                Discovered OpenAPI Endpoints ({report.openapi.title || report.host})
              </h3>
              <div style={{ maxHeight: 200, overflowY: "auto" }}>
                <table>
                  <thead>
                    <tr><th>Method</th><th>Path</th><th>Summary</th><th></th></tr>
                  </thead>
                  <tbody>
                    {report.openapi.endpoints.map((ep: any, i: number) => (
                      <tr key={i}>
                        <td><span className="tag">{ep.method}</span></td>
                        <td className="mono" style={{ fontSize: "0.78rem" }}>{ep.path}</td>
                        <td className="muted" style={{ fontSize: "0.76rem" }}>{ep.summary}</td>
                        <td>
                          {ep.method === "GET" && !String(ep.path).includes("{") && (
                            <button
                              type="button"
                              className="sm"
                              onClick={() => analyze(report.origin + ep.path)}
                            >
                              Probe
                            </button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {report.json_fields?.length > 0 && (
            <div>
              <h3 style={{ margin: "0 0 0.35rem", fontSize: "0.82rem", textTransform: "uppercase", color: "var(--muted)" }}>
                Discovered JSON Data Fields (Ready for Card Templates)
              </h3>
              <div style={{ maxHeight: 190, overflowY: "auto" }}>
                <table>
                  <thead>
                    <tr><th>Template Path</th><th>Type</th><th>Sample Value</th></tr>
                  </thead>
                  <tbody>
                    {report.json_fields.map((f: any, i: number) => (
                      <tr key={i}>
                        <td className="mono" style={{ fontSize: "0.78rem" }}>{`{{${f.path}}}`}</td>
                        <td><span className="tag">{f.type}</span></td>
                        <td className="muted" style={{ fontSize: "0.76rem" }}>{f.sample}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
