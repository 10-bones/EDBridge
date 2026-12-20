import React, { useEffect, useRef, useState } from "react";
import {
  BookOpen,
  CheckCircle,
  Copy,
  Download,
  FileCode,
  Globe,
  Package,
  Play,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Upload,
} from "lucide-react";
import {
  api,
  type AuthUser,
  type BridgePackSummary,
  type PackInspectReport,
  type PackRecipePreview,
} from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  onPacksChanged?: () => void | Promise<void>;
}

export const PacksPanel: React.FC<Props> = ({ notify, user, onPacksChanged }) => {
  const isAdmin = user?.role === "admin";
  const canPreviewRecipes = user?.role === "admin" || user?.role === "operator";

  const [packs, setPacks] = useState<BridgePackSummary[]>([]);
  const [destinations, setDestinations] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);

  // Upload & inspect state
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [inspectReport, setInspectReport] = useState<PackInspectReport | null>(null);
  const [overwriteInstall, setOverwriteInstall] = useState(true);

  // Companion personal config modal
  const [configModal, setConfigModal] = useState<{
    title: string;
    filename: string;
    content: string;
    hasToken: boolean;
  } | null>(null);

  // Recipe preview & import modal
  const [recipeModal, setRecipeModal] = useState<PackRecipePreview | null>(null);
  const [recipeOverwrite, setRecipeOverwrite] = useState(false);
  const [recipeDestId, setRecipeDestId] = useState("");
  const [applyingRecipe, setApplyingRecipe] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const [packsRes, cfgRes] = await Promise.all([
        api<{ packs: BridgePackSummary[] }>("/api/v1/packs"),
        isAdmin
          ? api<{ config?: { destinations?: Record<string, any> } }>("/api/v1/config").catch(
              () => ({ config: { destinations: {} } }),
            )
          : Promise.resolve({ config: { destinations: {} } }),
      ]);
      setPacks(packsRes.packs || []);
      setDestinations(Object.keys(cfgRes.config?.destinations || {}));
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const authHeaders = (): Record<string, string> => {
    const headers: Record<string, string> = {};
    const token = localStorage.getItem("edbridge_api_token");
    if (token) headers["Authorization"] = `Bearer ${token}`;
    return headers;
  };

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0] || null;
    setSelectedFile(file);
    setInspectReport(null);
    if (!file) return;
    setInspecting(true);
    try {
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/api/v1/packs/inspect", {
        method: "POST",
        headers: authHeaders(),
        body: form,
        credentials: "same-origin",
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      setInspectReport(data as PackInspectReport);
    } catch (err: any) {
      notify(`Archive inspection failed: ${err.message}`, true);
    } finally {
      setInspecting(false);
    }
  };

  const installSelectedArchive = async () => {
    if (!selectedFile) return;
    setInstalling(true);
    try {
      const form = new FormData();
      form.append("file", selectedFile);
      form.append("overwrite", overwriteInstall ? "true" : "false");
      const res = await fetch("/api/v1/packs/install", {
        method: "POST",
        headers: authHeaders(),
        body: form,
        credentials: "same-origin",
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      notify(`Installed pack '${data.pack_id}' v${data.version} and hot-reloaded`);
      setSelectedFile(null);
      setInspectReport(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      await load();
      await onPacksChanged?.();
    } catch (err: any) {
      notify(`Install failed: ${err.message}`, true);
    } finally {
      setInstalling(false);
    }
  };

  const uninstallPack = async (pack: BridgePackSummary) => {
    if (!window.confirm(`Uninstall pack '${pack.name}' (${pack.pack_id}) from disk and reload?`)) {
      return;
    }
    try {
      await api(`/api/v1/packs/${encodeURIComponent(pack.pack_id)}`, { method: "DELETE" });
      notify(`Uninstalled pack '${pack.pack_id}'`);
      await load();
      await onPacksChanged?.();
    } catch (err: any) {
      notify(`Uninstall failed: ${err.message}`, true);
    }
  };

  const openRecipePreview = async (packId: string, recipeId: string) => {
    try {
      const res = await api<{ recipe: PackRecipePreview }>(
        `/api/v1/packs/${encodeURIComponent(packId)}/recipes/${encodeURIComponent(recipeId)}`,
      );
      setRecipeModal(res.recipe);
      setRecipeOverwrite(false);
      setRecipeDestId(destinations[0] || "");
    } catch (err: any) {
      notify(`Failed loading recipe: ${err.message}`, true);
    }
  };

  const applyRecipe = async () => {
    if (!recipeModal) return;
    setApplyingRecipe(true);
    try {
      const res = await api<{
        applied: { templates: string[]; routes: string[]; targets: string[] };
        skipped: { templates: string[]; routes: string[]; targets: string[] };
      }>(
        `/api/v1/packs/${encodeURIComponent(recipeModal.pack_id)}/recipes/${encodeURIComponent(
          recipeModal.recipe_id,
        )}/apply`,
        {
          method: "POST",
          body: JSON.stringify({
            overwrite: recipeOverwrite,
            destination_id: recipeDestId || undefined,
          }),
        },
      );
      const totalApplied =
        res.applied.templates.length + res.applied.routes.length + res.applied.targets.length;
      const totalSkipped =
        res.skipped.templates.length + res.skipped.routes.length + res.skipped.targets.length;
      notify(
        `Applied recipe '${recipeModal.name}': ${totalApplied} imported` +
          (totalSkipped ? `, ${totalSkipped} skipped (already exist)` : ""),
      );
      setRecipeModal(null);
      await onPacksChanged?.();
    } catch (err: any) {
      notify(`Recipe import failed: ${err.message}`, true);
    } finally {
      setApplyingRecipe(false);
    }
  };

  const downloadCompanion = async (packId: string, companionId: string, fallbackName: string) => {
    try {
      const res = await fetch(
        `/api/v1/packs/${encodeURIComponent(packId)}/companions/${encodeURIComponent(companionId)}/download`,
        { headers: authHeaders(), credentials: "same-origin" },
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
              Bridge Packs bundle server-side plugins, sandboxed Studio tabs, AI skills, starter
              recipes, domain overrides, and immutable client companion downloads into one
              verifiable package (<code>bridge-pack.yaml</code> v1.0).
            </p>
          </div>
          <button className="sm" onClick={load} disabled={loading}>
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      {isAdmin && (
        <div className="card">
          <div className="row-between" style={{ marginBottom: "0.5rem" }}>
            <div>
              <h2 style={{ margin: 0, fontSize: "0.98rem" }}>
                <Upload size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
                Install Bridge Pack Archive (<code>.ebpack</code>)
              </h2>
              <p className="muted" style={{ fontSize: "0.78rem", margin: "3px 0 0" }}>
                Upload a portable <code>.ebpack</code> archive to verify its manifest, tree hash,
                and Ed25519 signature before installing and hot-reloading.
              </p>
            </div>
            <div className="row" style={{ gap: 8 }}>
              <input
                ref={fileInputRef}
                type="file"
                accept=".ebpack,.zip"
                onChange={handleFileChange}
                style={{ fontSize: "0.78rem", maxWidth: 260 }}
              />
            </div>
          </div>

          {inspecting && <div className="muted">Inspecting and verifying archive…</div>}

          {inspectReport && (
            <div
              style={{
                border: `1px solid ${inspectReport.ok ? "var(--accent)" : "var(--danger, #e55)"}`,
                borderRadius: 6,
                padding: "0.75rem",
                marginTop: "0.5rem",
                background: "var(--bg)",
              }}
            >
              <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                <div>
                  <b>{inspectReport.name || inspectReport.pack_id || "Unknown Pack"}</b>{" "}
                  {inspectReport.version && <span className="tag">v{inspectReport.version}</span>}{" "}
                  {inspectReport.signature_status === "publisher_signed" ? (
                    <span className="badge b-ok" title={inspectReport.signature_detail}>
                      <ShieldCheck size={11} /> Verified Ed25519
                    </span>
                  ) : (
                    <span className="badge b-warn" title={inspectReport.signature_detail}>
                      <ShieldAlert size={11} /> {inspectReport.signature_status}
                    </span>
                  )}
                  {inspectReport.already_installed && (
                    <span className="tag" style={{ marginLeft: 6 }}>
                      already installed ({inspectReport.installed_source})
                    </span>
                  )}
                </div>
                <div className="row" style={{ gap: 8 }}>
                  {inspectReport.already_installed &&
                    inspectReport.installed_source !== "entrypoint" && (
                      <label style={{ fontSize: "0.78rem", display: "flex", gap: 4 }}>
                        <input
                          type="checkbox"
                          checked={overwriteInstall}
                          onChange={(e) => setOverwriteInstall(e.target.checked)}
                        />
                        Replace existing
                      </label>
                    )}
                  <button
                    className="primary sm"
                    disabled={
                      !inspectReport.ok ||
                      installing ||
                      inspectReport.installed_source === "entrypoint"
                    }
                    onClick={installSelectedArchive}
                  >
                    <Upload size={12} /> {installing ? "Installing..." : "Install & Activate"}
                  </button>
                  <button
                    className="sm"
                    onClick={() => {
                      setSelectedFile(null);
                      setInspectReport(null);
                      if (fileInputRef.current) fileInputRef.current.value = "";
                    }}
                  >
                    Clear
                  </button>
                </div>
              </div>

              {inspectReport.description && (
                <div className="muted" style={{ fontSize: "0.78rem", marginTop: 4 }}>
                  {inspectReport.description}
                </div>
              )}

              <div className="row" style={{ gap: 6, flexWrap: "wrap", marginTop: 6 }}>
                {(inspectReport.plugins_checked || []).map((pid) => (
                  <span className="tag" key={pid}>
                    plugin: {pid}
                  </span>
                ))}
                {(inspectReport.skills || []).map((sid) => (
                  <span className="tag" key={sid}>
                    skill: {sid}
                  </span>
                ))}
                {(inspectReport.companions_checked || []).map((c) => (
                  <span className="tag" key={c.companion_id}>
                    companion: {c.filename || c.companion_id}
                  </span>
                ))}
                {(inspectReport.recipes || []).map((r) => (
                  <span className="tag" key={r.recipe_id}>
                    recipe: {r.name}
                  </span>
                ))}
              </div>

              {inspectReport.errors.length > 0 && (
                <div
                  className="warn-box"
                  style={{ marginTop: 8, fontSize: "0.78rem", borderColor: "var(--danger, #e55)" }}
                >
                  <b>Verification Errors:</b>
                  <ul style={{ margin: "4px 0 0 1.1rem", padding: 0 }}>
                    {inspectReport.errors.map((err, i) => (
                      <li key={i}>{err}</li>
                    ))}
                  </ul>
                </div>
              )}

              {inspectReport.warnings.length > 0 && (
                <div className="warn-box" style={{ marginTop: 8, fontSize: "0.78rem" }}>
                  <b>Warnings:</b>
                  <ul style={{ margin: "4px 0 0 1.1rem", padding: 0 }}>
                    {inspectReport.warnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {packs.length === 0 ? (
        <div className="card">
          <p className="muted" style={{ margin: 0 }}>
            No Bridge Packs are currently loaded. Upload a <code>.ebpack</code> archive above,
            install a pack wheel (<code>pip install ...</code>), or place a pack in your{" "}
            <code>packs/</code> directory. Run <code>edbridge new-pack my_domain</code> to scaffold
            one.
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
              {isAdmin && pack.source === "directory" && (
                <button
                  className="sm danger"
                  title="Remove this directory/.ebpack pack from disk and reload"
                  onClick={() => uninstallPack(pack)}
                >
                  <Trash2 size={12} /> Uninstall
                </button>
              )}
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
            </div>

            {pack.recipes.length > 0 && (
              <div style={{ marginTop: "0.5rem", marginBottom: "0.75rem" }}>
                <h3 style={{ fontSize: "0.88rem", marginBottom: "0.45rem" }}>
                  <BookOpen size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
                  Starter Recipes (Templates &amp; Routes)
                </h3>
                <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                  {pack.recipes.map((rec) => (
                    <div
                      key={rec.recipe_id}
                      style={{
                        border: "1px solid var(--border)",
                        borderRadius: 6,
                        padding: "0.5rem 0.65rem",
                        background: "var(--bg)",
                        display: "flex",
                        alignItems: "center",
                        gap: 10,
                      }}
                    >
                      <div>
                        <b style={{ fontSize: "0.82rem" }}>{rec.name}</b>
                        {rec.description && (
                          <div className="muted" style={{ fontSize: "0.74rem" }}>
                            {rec.description}
                          </div>
                        )}
                      </div>
                      {canPreviewRecipes && (
                        <button
                          className="sm primary"
                          onClick={() => openRecipePreview(pack.pack_id, rec.recipe_id)}
                        >
                          <Play size={11} /> {isAdmin ? "Preview & Import" : "Preview"}
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}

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

      {recipeModal && (
        <div className="card" style={{ borderColor: "var(--accent)" }}>
          <div className="row-between" style={{ marginBottom: "0.5rem" }}>
            <h2 style={{ margin: 0 }}>
              <BookOpen size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
              Starter Recipe: {recipeModal.name} (<code>{recipeModal.recipe_id}</code>)
            </h2>
            <button className="sm" onClick={() => setRecipeModal(null)}>
              Close
            </button>
          </div>
          {recipeModal.description && (
            <p className="muted" style={{ fontSize: "0.8rem", marginTop: 0 }}>
              {recipeModal.description}
            </p>
          )}
          <div className="row" style={{ gap: 6, flexWrap: "wrap", marginBottom: "0.6rem" }}>
            {Object.keys(recipeModal.templates).map((tid) => (
              <span className="tag" key={`t:${tid}`}>
                template: {tid}
                {recipeModal.conflicts.templates.includes(tid) ? " (exists)" : ""}
              </span>
            ))}
            {Object.keys(recipeModal.targets).map((tid) => (
              <span className="tag" key={`src:${tid}`}>
                target: {tid}
                {recipeModal.conflicts.targets.includes(tid) ? " (exists)" : ""}
              </span>
            ))}
            {Object.keys(recipeModal.routes).map((rid) => (
              <span className="tag" key={`r:${rid}`}>
                route: {rid}
                {recipeModal.conflicts.routes.includes(rid) ? " (exists)" : ""}
              </span>
            ))}
          </div>

          {isAdmin && (
            <div
              className="row-between"
              style={{ gap: 10, flexWrap: "wrap", marginBottom: "0.65rem" }}
            >
              <div className="row" style={{ gap: 10, flexWrap: "wrap" }}>
                {Object.keys(recipeModal.routes).length > 0 && destinations.length > 0 && (
                  <label style={{ fontSize: "0.78rem", display: "flex", alignItems: "center", gap: 6 }}>
                    Bind Route Destination:
                    <select
                      value={recipeDestId}
                      onChange={(e) => setRecipeDestId(e.target.value)}
                      style={{ fontSize: "0.78rem", padding: "0.2rem 0.4rem" }}
                    >
                      <option value="">(Keep recipe default)</option>
                      {destinations.map((d) => (
                        <option key={d} value={d}>
                          {d}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                <label style={{ fontSize: "0.78rem", display: "flex", alignItems: "center", gap: 5 }}>
                  <input
                    type="checkbox"
                    checked={recipeOverwrite}
                    onChange={(e) => setRecipeOverwrite(e.target.checked)}
                  />
                  Overwrite existing IDs
                </label>
              </div>
              <button
                className="primary sm"
                disabled={applyingRecipe}
                onClick={applyRecipe}
              >
                <CheckCircle size={12} /> {applyingRecipe ? "Importing..." : "Import Into Config"}
              </button>
            </div>
          )}

          <pre
            style={{
              margin: 0,
              padding: "0.75rem",
              background: "var(--bg)",
              borderRadius: 6,
              overflowX: "auto",
              fontSize: "0.76rem",
              maxHeight: 280,
            }}
          >
            {JSON.stringify(
              {
                templates: recipeModal.templates,
                targets: recipeModal.targets,
                routes: recipeModal.routes,
              },
              null,
              2,
            )}
          </pre>
        </div>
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
