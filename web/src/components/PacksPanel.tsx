import React, { useEffect, useState } from "react";
import {
  CheckCircle,
  Copy,
  Download,
  FileCode,
  Globe,
  Package,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { api, type BridgePackSummary } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
}

export const PacksPanel: React.FC<Props> = ({ notify }) => {
  const [packs, setPacks] = useState<BridgePackSummary[]>([]);
  const [loading, setLoading] = useState(false);
  const [configModal, setConfigModal] = useState<{
    title: string;
    filename: string;
    content: string;
    hasToken: boolean;
  } | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const res = await api<{ packs: BridgePackSummary[] }>("/api/v1/packs");
      setPacks(res.packs || []);
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const downloadCompanion = async (packId: string, companionId: string, fallbackName: string) => {
    try {
      const headers: Record<string, string> = {};
      const token = localStorage.getItem("edbridge_api_token");
      if (token) headers["Authorization"] = `Bearer ${token}`;
      const res = await fetch(
        `/api/v1/packs/${encodeURIComponent(packId)}/companions/${encodeURIComponent(companionId)}/download`,
        { headers, credentials: "same-origin" },
      );
      if (!res.ok) {
        const txt = await res.text();
        throw new Error(txt || `HTTP ${res.status}`);
      }
      const blob = await res.blob();
      const sha = res.headers.get("X-EDBridge-Companion-SHA256") || "";
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = fallbackName || `${companionId}.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      notify(
        sha
          ? `Downloaded ${fallbackName || companionId} (SHA-256: ${sha.slice(0, 12)}…)`
          : `Downloaded ${fallbackName || companionId}`,
      );
    } catch (err: any) {
      notify(`Download failed: ${err.message}`, true);
    }
  };

  const generateConfig = async (packId: string, companionId: string, title: string) => {
    try {
      const res = await api<{
        filename: string;
        content: string;
        has_token: boolean;
      }>(
        `/api/v1/packs/${encodeURIComponent(packId)}/companions/${encodeURIComponent(companionId)}/config`,
        { method: "POST", body: JSON.stringify({}) },
      );
      setConfigModal({
        title,
        filename: res.filename,
        content: res.content,
        hasToken: res.has_token,
      });
    } catch (err: any) {
      notify(`Failed generating config: ${err.message}`, true);
    }
  };

  const downloadTextFile = (filename: string, content: string) => {
    const blob = new Blob([content], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  return (
    <div>
      <div className="card">
        <div className="row-between">
          <div>
            <h2 style={{ marginBottom: 4 }}>
              <Package size={16} style={{ verticalAlign: "middle", marginRight: 6 }} />
              Installed Bridge Packs &amp; Client Companions
            </h2>
            <p className="muted" style={{ fontSize: "0.82rem", margin: 0 }}>
              Bridge Packs bundle server-side plugins, sandboxed Studio tabs, domain overrides, and
              immutable client companion downloads into one verifiable package (
              <code>bridge-pack.yaml</code> v1.0).
            </p>
          </div>
          <button className="sm" onClick={load} disabled={loading}>
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      {packs.length === 0 ? (
        <div className="card">
          <p className="muted" style={{ margin: 0 }}>
            No Bridge Packs are currently loaded. Install a pack wheel (<code>pip install ...</code>)
            or place an unpacked pack / <code>.ebpack</code> archive in your <code>packs/</code>{" "}
            directory. Run <code>edbridge new-pack my_domain</code> to scaffold one.
          </p>
        </div>
      ) : (
        packs.map((pack) => (
          <div className="card" key={pack.pack_id}>
            <div className="row-between" style={{ marginBottom: "0.5rem" }}>
              <div>
                <h2 style={{ margin: 0 }}>
                  {pack.name} <span className="tag">v{pack.version}</span>{" "}
                  <span className="tag">{pack.source}</span>{" "}
                  {pack.signature_status === "publisher_signed" ? (
                    <span className="badge b-ok" title={pack.signature_detail}>
                      <ShieldCheck size={11} /> Signed
                    </span>
                  ) : (
                    <span className="badge b-warn" title={pack.signature_detail}>
                      <ShieldAlert size={11} /> {pack.signature_status}
                    </span>
                  )}
                </h2>
                <div className="muted" style={{ fontSize: "0.8rem", marginTop: 3 }}>
                  {pack.description}
                  {pack.tree_sha256 && (
                    <span style={{ marginLeft: 8 }}>
                      • Tree SHA-256: <code>{pack.tree_sha256.slice(0, 12)}…</code>
                    </span>
                  )}
                </div>
              </div>
            </div>

            <div className="row" style={{ gap: 6, flexWrap: "wrap", marginBottom: "0.75rem" }}>
              {pack.plugins.map((p) => (
                <span className="tag" key={p.plugin_id}>
                  plugin: {p.plugin_id} ({p.isolation})
                </span>
              ))}
              {pack.studio_tabs.map((t) => (
                <span className="tag" key={t.tab_id}>
                  tab: {t.label}
                </span>
              ))}
              {pack.recipes.map((r) => (
                <span className="tag" key={r.recipe_id}>
                  recipe: {r.name}
                </span>
              ))}
            </div>

            {pack.companions.length > 0 && (
              <div style={{ marginTop: "0.75rem" }}>
                <h3 style={{ fontSize: "0.88rem", marginBottom: "0.5rem" }}>
                  <Download size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                  Client-Side Companions (Immutable Signed Downloads)
                </h3>
                {pack.companions.map((comp) => (
                  <div
                    key={comp.companion_id}
                    style={{
                      border: "1px solid var(--border)",
                      borderRadius: 6,
                      padding: "0.75rem",
                      marginBottom: "0.5rem",
                      background: "var(--bg)",
                    }}
                  >
                    <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                      <div>
                        <b>{comp.name}</b>{" "}
                        {comp.target_host && (
                          <span className="tag">
                            {comp.target_host} {comp.target_host_versions}
                          </span>
                        )}
                        <div className="muted" style={{ fontSize: "0.78rem", marginTop: 2 }}>
                          {comp.description}
                        </div>
                        {comp.sha256 && (
                          <div className="muted" style={{ fontSize: "0.74rem", marginTop: 2 }}>
                            Archive: <code>{comp.filename}</code> • SHA-256:{" "}
                            <code>{comp.sha256.slice(0, 16)}…</code>
                          </div>
                        )}
                      </div>
                      <div className="row" style={{ gap: 6 }}>
                        <button
                          className="primary sm"
                          onClick={() =>
                            downloadCompanion(pack.pack_id, comp.companion_id, comp.filename)
                          }
                        >
                          <Download size={12} /> Download {comp.filename || "Archive"}
                        </button>
                        <button
                          className="sm"
                          onClick={() =>
                            generateConfig(pack.pack_id, comp.companion_id, comp.name)
                          }
                        >
                          <FileCode size={12} /> Personal Config
                        </button>
                      </div>
                    </div>
                    {comp.install_steps && comp.install_steps.length > 0 && (
                      <ol
                        className="muted"
                        style={{ fontSize: "0.76rem", margin: "0.5rem 0 0 1.2rem", padding: 0 }}
                      >
                        {comp.install_steps.map((step, idx) => (
                          <li key={idx}>{step}</li>
                        ))}
                      </ol>
                    )}
                  </div>
                ))}
              </div>
            )}

            {pack.artifacts.length > 0 && (
              <div style={{ marginTop: "0.75rem" }}>
                <h3 style={{ fontSize: "0.88rem", marginBottom: "0.4rem" }}>
                  <Globe size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                  Declared External Artifacts &amp; Outbound Hosts
                </h3>
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  {pack.artifacts.map((art) => (
                    <span className="tag" key={art.artifact_id} title={art.description}>
                      {art.name} ({art.kind}
                      {art.allowed_hosts?.length ? `: ${art.allowed_hosts.join(", ")}` : ""})
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>
        ))
      )}

      {configModal && (
        <div className="card" style={{ borderColor: "var(--accent)" }}>
          <div className="row-between" style={{ marginBottom: "0.5rem" }}>
            <h2 style={{ margin: 0 }}>
              <CheckCircle size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
              {configModal.title} — <code>{configModal.filename}</code>
            </h2>
            <div className="row" style={{ gap: 6 }}>
              <button
                className="sm"
                onClick={() => {
                  navigator.clipboard?.writeText(configModal.content);
                  notify("Copied config snippet to clipboard");
                }}
              >
                <Copy size={12} /> Copy
              </button>
              <button
                className="primary sm"
                onClick={() => downloadTextFile(configModal.filename, configModal.content)}
              >
                <Download size={12} /> Save File
              </button>
              <button className="sm" onClick={() => setConfigModal(null)}>
                Close
              </button>
            </div>
          </div>
          {!configModal.hasToken && (
            <div className="warn-box" style={{ marginBottom: "0.5rem", fontSize: "0.78rem" }}>
              No ingest token was configured yet for this target. Set an ingest token on the target
              or paste one into <code>ingest_token</code> below.
            </div>
          )}
          <pre
            style={{
              margin: 0,
              padding: "0.75rem",
              background: "var(--bg)",
              borderRadius: 6,
              overflowX: "auto",
              fontSize: "0.78rem",
            }}
          >
            {configModal.content}
          </pre>
        </div>
      )}
    </div>
  );
};
