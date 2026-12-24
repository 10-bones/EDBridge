import React, { useEffect, useRef, useState } from "react";
import {
  BookOpen,
  CheckCircle,
  Copy,
  Download,
  ExternalLink,
  FileCode,
  Globe,
  Link2,
  Package,
  Play,
  RotateCcw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
  Upload,
} from "lucide-react";
import {
  api,
  type AuthUser,
  type BridgePackSummary,
  type PackCatalogEntry,
  type PackCatalogResponse,
  type PackInspectReport,
  type PackRecipePreview,
  type PackUpdateItem,
  type UpdateStatusResponse,
} from "../api";
import { PostInstallSetupPanel } from "./PostInstallSetupPanel";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user?: AuthUser | null;
  initialTab?: "upload" | "url" | "catalog";
  onPacksChanged?: () => void | Promise<void>;
  onUpdatesChanged?: () => void | Promise<void>;
  onOpenUpdateSettings?: () => void;
}

export const PacksPanel: React.FC<Props> = ({
  notify,
  user,
  initialTab = "upload",
  onPacksChanged,
  onUpdatesChanged,
  onOpenUpdateSettings,
}) => {
  const isAdmin = user?.role === "admin";
  const canPreviewRecipes = user?.role === "admin" || user?.role === "operator";

  const [packs, setPacks] = useState<BridgePackSummary[]>([]);
  const [catalogUrls, setCatalogUrls] = useState<string[]>([]);
  const [officialKey, setOfficialKey] = useState<{
    publisher: string;
    key_id: string;
    trusted: boolean;
  } | null>(null);
  const [trustingOfficial, setTrustingOfficial] = useState(false);
  const [destinations, setDestinations] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [availableUpdates, setAvailableUpdates] = useState<PackUpdateItem[]>([]);
  const [updateStatus, setUpdateStatus] = useState<UpdateStatusResponse | null>(null);

  // Admin installer mode & upload / URL / catalog state
  const [installTab, setInstallTab] = useState<"upload" | "url" | "catalog">(initialTab);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [remoteUrl, setRemoteUrl] = useState("");
  const [remoteSha256, setRemoteSha256] = useState("");
  const [catalogUrlInput, setCatalogUrlInput] = useState("");
  const [catalogFilter, setCatalogFilter] = useState("");
  const [fetchingCatalog, setFetchingCatalog] = useState(false);
  const [catalogData, setCatalogData] = useState<PackCatalogResponse | null>(null);
  const [installingUrl, setInstallingUrl] = useState<string | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [rollingBackPackId, setRollingBackPackId] = useState<string | null>(null);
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

  // Post-install Guided Quick Setup state
  const [quickSetupPackIds, setQuickSetupPackIds] = useState<string[] | null>(null);
  const [justInstalledPack, setJustInstalledPack] = useState<{
    pack_id: string;
    version?: string;
  } | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const [packsRes, cfgRes, updRes] = await Promise.all([
        api<{
          packs: BridgePackSummary[];
          pack_catalog_urls?: string[];
          official_publisher_key?: { publisher: string; key_id: string; trusted: boolean };
        }>("/api/v1/packs"),
        isAdmin
          ? api<{ config?: { destinations?: Record<string, any> } }>("/api/v1/config").catch(
              () => ({ config: { destinations: {} } }),
            )
          : Promise.resolve({ config: { destinations: {} } }),
        isAdmin
          ? api<UpdateStatusResponse>("/api/v1/updates/status").catch(() => null)
          : Promise.resolve(null),
      ]);
      setPacks(packsRes.packs || []);
      const urls = packsRes.pack_catalog_urls || [];
      setCatalogUrls(urls);
      if (packsRes.official_publisher_key) {
        setOfficialKey(packsRes.official_publisher_key);
      }
      if (urls.length > 0 && !catalogUrlInput) {
        setCatalogUrlInput(urls[0]);
      }
      setDestinations(Object.keys(cfgRes.config?.destinations || {}));
      if (updRes && typeof updRes === "object" && "core" in updRes) {
        setUpdateStatus(updRes);
        setAvailableUpdates((updRes.packs || []).filter((u) => u.update_available));
      }
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  useEffect(() => {
    setInstallTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    if (isAdmin && installTab === "catalog" && !catalogData && !fetchingCatalog && catalogUrlInput) {
      void fetchCatalog(catalogUrlInput, true);
    }
  }, [isAdmin, installTab, catalogUrlInput]);

  const authHeaders = (): Record<string, string> => {
    const headers: Record<string, string> = {};
    const token = localStorage.getItem("edbridge_api_token");
    if (token) headers["Authorization"] = `Bearer ${token}`;
    return headers;
  };

  const parseResponseJson = async (res: Response): Promise<any> => {
    const text = await res.text();
    try {
      return text ? JSON.parse(text) : {};
    } catch {
      return { error: text.slice(0, 300) || `HTTP ${res.status}` };
    }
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
      const data = await parseResponseJson(res);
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
    if (!selectedFile && !inspectReport?.source_url) return;
    setInstalling(true);
    try {
      let data: any;
      if (inspectReport?.source_url) {
        data = await api("/api/v1/packs/install-url", {
          method: "POST",
          body: JSON.stringify({
            url: inspectReport.source_url,
            sha256: inspectReport.archive_sha256 || remoteSha256.trim(),
            overwrite: overwriteInstall,
          }),
        });
      } else if (selectedFile) {
        const form = new FormData();
        form.append("file", selectedFile);
        form.append("overwrite", overwriteInstall ? "true" : "false");
        const res = await fetch("/api/v1/packs/install", {
          method: "POST",
          headers: authHeaders(),
          body: form,
          credentials: "same-origin",
        });
        data = await parseResponseJson(res);
        if (!res.ok) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
      }
      notify(`Installed pack '${data.pack_id}' v${data.version} and hot-reloaded`);
      setJustInstalledPack({ pack_id: data.pack_id, version: data.version });
      setSelectedFile(null);
      setInspectReport(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      await load();
      await onPacksChanged?.();
      if (catalogData?.catalog_url) {
        void fetchCatalog(catalogData.catalog_url, true);
      }
    } catch (err: any) {
      notify(`Install failed: ${err.message}`, true);
    } finally {
      setInstalling(false);
    }
  };

  const inspectFromUrl = async (targetUrl?: string, expectedSha?: string) => {
    const url = (targetUrl ?? remoteUrl).trim();
    const sha = (expectedSha ?? remoteSha256).trim();
    if (!url) {
      notify("Enter a .ebpack archive URL first", true);
      return;
    }
    setSelectedFile(null);
    setInspectReport(null);
    setInspecting(true);
    try {
      const report = await api<PackInspectReport>("/api/v1/packs/inspect-url", {
        method: "POST",
        body: JSON.stringify({ url, sha256: sha }),
      });
      setInspectReport(report);
    } catch (err: any) {
      notify(`Remote inspection failed: ${err.message}`, true);
    } finally {
      setInspecting(false);
    }
  };

  const fetchCatalog = async (overrideUrl?: string, silent = false) => {
    const url = (overrideUrl ?? catalogUrlInput).trim();
    if (!url) {
      if (!silent) notify("Enter a pack-index.json catalog URL first", true);
      return;
    }
    setFetchingCatalog(true);
    try {
      const res = await api<PackCatalogResponse>("/api/v1/packs/catalog", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      setCatalogData(res);
      if (!silent) {
        notify(`Loaded catalog '${res.catalog_name}' (${res.packs.length} packs)`);
      }
    } catch (err: any) {
      if (!silent) notify(`Catalog fetch failed: ${err.message}`, true);
    } finally {
      setFetchingCatalog(false);
    }
  };

  const checkUpdates = async () => {
    setCheckingUpdates(true);
    try {
      const res = await api<UpdateStatusResponse>("/api/v1/updates/check", {
        method: "POST",
        body: JSON.stringify({}),
      });
      setUpdateStatus(res);
      const pending = (res.packs || []).filter((u) => u.update_available);
      setAvailableUpdates(pending);
      await onUpdatesChanged?.();
      const parts: string[] = [];
      if (res.core_update_available && res.core?.latest_version) {
        parts.push(`Core v${res.core.latest_version}`);
      }
      if (pending.length > 0) {
        parts.push(`${pending.length} pack update(s)`);
      }
      if (parts.length > 0) {
        notify(`Updates available: ${parts.join(" + ")}`);
      } else {
        notify("Core and all installed packs are up to date");
      }
    } catch (err: any) {
      notify(`Update check failed: ${err.message}`, true);
    } finally {
      setCheckingUpdates(false);
    }
  };

  const installCatalogEntry = async (entry: PackCatalogEntry) => {
    setInstallingUrl(entry.download_url);
    try {
      const data = await api<{ pack_id: string; version: string }>("/api/v1/packs/install-url", {
        method: "POST",
        body: JSON.stringify({
          url: entry.download_url,
          sha256: entry.sha256 || "",
          overwrite: true,
        }),
      });
      notify(`Installed pack '${data.pack_id}' v${data.version} from catalog`);
      setJustInstalledPack({ pack_id: data.pack_id, version: data.version });
      setAvailableUpdates((prev) => prev.filter((u) => u.pack_id !== data.pack_id));
      await load();
      await onPacksChanged?.();
      if (catalogData?.catalog_url) {
        void fetchCatalog(catalogData.catalog_url, true);
      }
    } catch (err: any) {
      notify(`Catalog install failed: ${err.message}`, true);
    } finally {
      setInstallingUrl(null);
    }
  };

  const filteredCatalogPacks = (catalogData?.packs || []).filter((entry) => {
    const q = catalogFilter.trim().toLowerCase();
    if (!q) return true;
    return (
      entry.pack_id.toLowerCase().includes(q) ||
      entry.name.toLowerCase().includes(q) ||
      entry.description.toLowerCase().includes(q) ||
      entry.author.toLowerCase().includes(q) ||
      entry.tags.some((t) => t.toLowerCase().includes(q))
    );
  });

  const trustOfficialKey = async () => {
    setTrustingOfficial(true);
    try {
      const res = await api<{ key_id: string; publisher: string }>(
        "/api/v1/security/trust-official-key",
        { method: "POST" },
      );
      setOfficialKey({ publisher: res.publisher, key_id: res.key_id, trusted: true });
      notify(`Trusted ${res.publisher} signing key (${res.key_id})`);
      await load();
      await onPacksChanged?.();
      if (catalogData?.catalog_url) {
        void fetchCatalog(catalogData.catalog_url, true);
      }
    } catch (err: any) {
      notify(`Failed to trust official key: ${err.message}`, true);
    } finally {
      setTrustingOfficial(false);
    }
  };

  const rollbackPack = async (pack: BridgePackSummary) => {
    const targetVer = pack.rollback_version ? `v${pack.rollback_version}` : "its previous version";
    if (
      !window.confirm(
        `Roll back pack '${pack.name}' (${pack.pack_id}) from v${pack.version} to ${targetVer} and reload?`,
      )
    ) {
      return;
    }
    setRollingBackPackId(pack.pack_id);
    try {
      const res = await api<{
        pack_id: string;
        version: string;
        rolled_back_from?: string;
        rolled_back_to?: string;
      }>(`/api/v1/packs/${encodeURIComponent(pack.pack_id)}/rollback`, { method: "POST" });
      notify(
        `Rolled back '${pack.pack_id}' from v${res.rolled_back_from || pack.version} to v${
          res.rolled_back_to || res.version
        }`,
      );
      await load();
      await onPacksChanged?.();
      await onUpdatesChanged?.();
      if (catalogData?.catalog_url) {
        void fetchCatalog(catalogData.catalog_url, true);
      }
    } catch (err: any) {
      notify(`Rollback failed: ${err.message}`, true);
    } finally {
      setRollingBackPackId(null);
    }
  };

  const uninstallPack = async (pack: BridgePackSummary) => {
    if (!window.confirm(`Uninstall pack '${pack.name}' (${pack.pack_id}) from disk and reload?`)) {
      return;
    }
    try {
      await api(`/api/v1/packs/${encodeURIComponent(pack.pack_id)}`, { method: "DELETE" });
      notify(`Uninstalled pack '${pack.pack_id}'`);
      setQuickSetupPackIds((prev) => (prev?.includes(pack.pack_id) ? null : prev));
      setJustInstalledPack((prev) => (prev?.pack_id === pack.pack_id ? null : prev));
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
            <h2 style={{ marginBottom: 4, justifyContent: "flex-start", gap: 6 }}>
              <Package size={16} />
              Installed Bridge Packs &amp; Client Companions
            </h2>
            <p className="muted" style={{ fontSize: "0.82rem", margin: 0 }}>
              Bridge Packs bundle server-side plugins, sandboxed Studio tabs, AI skills, starter
              recipes, domain overrides, and immutable client companion downloads into one
              verifiable package (<code>bridge-pack.yaml</code> v1.0).
            </p>
          </div>
          <div className="row" style={{ gap: 6 }}>
            {isAdmin && (
              <button
                id="check-pack-updates-btn"
                className="sm"
                onClick={checkUpdates}
                disabled={checkingUpdates}
              >
                <Globe size={12} /> {checkingUpdates ? "Checking..." : "Check Updates"}
              </button>
            )}
            <button className="sm" onClick={load} disabled={loading}>
              {loading ? "Refreshing..." : "Refresh"}
            </button>
          </div>
        </div>
        {isAdmin && updateStatus?.core_update_available && updateStatus.core?.latest_version && (
          <div
            id="core-update-banner"
            className="row-between"
            style={{
              marginTop: "0.75rem",
              padding: "0.65rem 0.75rem",
              borderRadius: 6,
              border: "1px solid var(--accent)",
              background: "var(--bg)",
              gap: 8,
              flexWrap: "wrap",
              fontSize: "0.82rem",
            }}
          >
            <div>
              <span className="badge b-warn" style={{ marginRight: 6 }}>
                Core Update
              </span>
              <b>ED-Bridge Core</b>{" "}
              <span className="tag">
                v{updateStatus.core.current_version} → v{updateStatus.core.latest_version}
              </span>
            </div>
            {updateStatus.core.release_url && (
              <a
                className="btn sm primary"
                href={updateStatus.core.release_url}
                target="_blank"
                rel="noopener noreferrer"
                style={{ textDecoration: "none", display: "inline-flex", alignItems: "center", gap: 4 }}
              >
                <ExternalLink size={12} /> View Release Notes
              </a>
            )}
          </div>
        )}
        {availableUpdates.length > 0 && (
          <div
            style={{
              marginTop: "0.75rem",
              padding: "0.65rem 0.75rem",
              borderRadius: 6,
              border: "1px solid var(--accent)",
              background: "var(--bg)",
              display: "grid",
              gap: 6,
            }}
          >
            <div style={{ fontWeight: 600, fontSize: "0.82rem" }}>
              Updates Available ({availableUpdates.length})
            </div>
            {availableUpdates.map((u) => (
              <div
                key={u.pack_id}
                className="row-between"
                style={{ gap: 8, flexWrap: "wrap", fontSize: "0.8rem" }}
              >
                <span>
                  <b>{u.name}</b>{" "}
                  <span className="tag">
                    v{u.installed_version} → v{u.latest_version}
                  </span>
                </span>
                {u.can_auto_update ? (
                  <button
                    className="primary sm"
                    disabled={installingUrl === u.download_url}
                    onClick={() =>
                      installCatalogEntry({
                        pack_id: u.pack_id,
                        name: u.name,
                        version: u.latest_version || "",
                        description: "",
                        author: "",
                        license: "",
                        min_core_version: "",
                        homepage: "",
                        tags: [],
                        download_url: u.download_url,
                        sha256: u.sha256,
                        publisher: "",
                        key_id: "",
                        plugins: [],
                        companions: [],
                        already_installed: true,
                        installed_version: u.installed_version,
                        installed_source: u.source,
                        update_available: true,
                      })
                    }
                  >
                    <Download size={12} />{" "}
                    {installingUrl === u.download_url
                      ? "Updating..."
                      : `Update to v${u.latest_version}`}
                  </button>
                ) : u.core_compatible === false ? (
                  <span className="badge b-warn" style={{ fontSize: "0.75rem" }}>
                    Requires Core &gt;= v{u.min_core_version || "?"}
                  </span>
                ) : (
                  <span className="muted" style={{ fontSize: "0.75rem" }}>
                    Installed via {u.source} (update via pip)
                  </span>
                )}
              </div>
            ))}
          </div>
        )}
        {isAdmin && updateStatus && (
          <div
            className="row-between"
            style={{
              marginTop: "0.65rem",
              paddingTop: "0.5rem",
              borderTop: "1px solid var(--border)",
              fontSize: "0.75rem",
              gap: 8,
              flexWrap: "wrap",
            }}
          >
            <span className="muted">
              Background update checks:{" "}
              <b>
                {updateStatus.enabled
                  ? `On (every ${updateStatus.interval_hours}h)`
                  : "Off (opt-in)"}
              </b>
              {updateStatus.last_checked_at && (
                <>
                  {" · "}Last checked:{" "}
                  <code>{updateStatus.last_checked_at.replace("T", " ").slice(0, 19)} UTC</code>
                </>
              )}
            </span>
            {onOpenUpdateSettings && (
              <button className="sm" onClick={onOpenUpdateSettings}>
                Update Settings
              </button>
            )}
          </div>
        )}
      </div>

      {isAdmin && (
        <div className="card">
          <div className="row-between" style={{ marginBottom: "0.6rem", flexWrap: "wrap", gap: 8 }}>
            <div>
              <h2 style={{ margin: 0, fontSize: "0.98rem", justifyContent: "flex-start", gap: 6 }}>
                <Upload size={15} />
                Install Bridge Pack
              </h2>
              <p className="muted" style={{ fontSize: "0.78rem", margin: "3px 0 0" }}>
                Upload a local <code>.ebpack</code> archive, install directly from a URL, or browse
                a static signed <code>pack-index.json</code> catalog. All remote fetches enforce
                outbound SSRF rules, SHA-256 checksums, and Ed25519 trust policy.
              </p>
            </div>
            <div className="row" style={{ gap: 4 }}>
              <button
                className={installTab === "upload" ? "primary sm" : "sm"}
                onClick={() => setInstallTab("upload")}
              >
                <Upload size={12} /> Upload File
              </button>
              <button
                className={installTab === "url" ? "primary sm" : "sm"}
                onClick={() => setInstallTab("url")}
              >
                <Link2 size={12} /> Install from URL
              </button>
              <button
                className={installTab === "catalog" ? "primary sm" : "sm"}
                onClick={() => setInstallTab("catalog")}
              >
                <Globe size={12} /> Browse Catalog
              </button>
            </div>
          </div>

          {officialKey && (
            <div
              className="row-between"
              style={{
                gap: 8,
                flexWrap: "wrap",
                marginBottom: "0.65rem",
                padding: "0.45rem 0.65rem",
                borderRadius: 6,
                border: "1px solid var(--border)",
                background: "var(--bg)",
                fontSize: "0.78rem",
              }}
            >
              {officialKey.trusted ? (
                <span className="row" style={{ gap: 6 }}>
                  <ShieldCheck size={14} style={{ color: "var(--ok, #3fb950)" }} />
                  <span>
                    <b>{officialKey.publisher}</b> signing key trusted (<code>{officialKey.key_id}</code>)
                  </span>
                </span>
              ) : (
                <>
                  <span className="muted">
                    Opt-in trust: pin the <b>{officialKey.publisher}</b> Ed25519 key (
                    <code>{officialKey.key_id}</code>) to verify signed official packs and catalogs.
                  </span>
                  <button
                    id="trust-official-key-btn"
                    className="primary sm"
                    disabled={trustingOfficial}
                    onClick={trustOfficialKey}
                  >
                    <ShieldCheck size={12} />{" "}
                    {trustingOfficial ? "Trusting..." : "Trust Official ED-Bridge Key"}
                  </button>
                </>
              )}
            </div>
          )}

          {installTab === "upload" && (
            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              <input
                ref={fileInputRef}
                type="file"
                accept=".ebpack,.zip"
                onChange={handleFileChange}
                style={{ fontSize: "0.78rem", maxWidth: 320 }}
              />
              <span className="muted" style={{ fontSize: "0.76rem" }}>
                Select a <code>.ebpack</code> archive to verify its manifest, tree hash, and
                Ed25519 signature before activation.
              </span>
            </div>
          )}

          {installTab === "url" && (
            <div style={{ display: "grid", gap: 8 }}>
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <input
                  type="url"
                  placeholder="https://example.org/releases/my-pack.ebpack"
                  value={remoteUrl}
                  onChange={(e) => setRemoteUrl(e.target.value)}
                  style={{ flex: "2 1 280px" }}
                />
                <input
                  type="text"
                  placeholder="Optional expected SHA-256 (64 hex chars)"
                  value={remoteSha256}
                  onChange={(e) => setRemoteSha256(e.target.value)}
                  style={{ flex: "1 1 220px", fontFamily: "monospace", fontSize: "0.78rem" }}
                />
                <button
                  className="primary sm"
                  disabled={inspecting || !remoteUrl.trim()}
                  onClick={() => inspectFromUrl()}
                >
                  <Search size={12} /> {inspecting ? "Inspecting..." : "Inspect URL"}
                </button>
              </div>
            </div>
          )}

          {installTab === "catalog" && (
            <div style={{ display: "grid", gap: 10 }}>
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <input
                  type="url"
                  placeholder="https://example.org/pack-index.json"
                  value={catalogUrlInput}
                  onChange={(e) => setCatalogUrlInput(e.target.value)}
                  style={{ flex: "1 1 320px" }}
                />
                <button
                  className="primary sm"
                  disabled={fetchingCatalog || !catalogUrlInput.trim()}
                  onClick={() => fetchCatalog()}
                >
                  <Globe size={12} /> {fetchingCatalog ? "Loading..." : "Fetch Catalog"}
                </button>
              </div>

              {catalogUrls.length > 0 && (
                <div className="row" style={{ gap: 6, flexWrap: "wrap", fontSize: "0.76rem" }}>
                  <span className="muted">Configured catalogs:</span>
                  {catalogUrls.map((u) => (
                    <button
                      key={u}
                      className="sm"
                      onClick={() => {
                        setCatalogUrlInput(u);
                        void fetchCatalog(u);
                      }}
                    >
                      {u}
                    </button>
                  ))}
                </div>
              )}

              {catalogData && (
                <div
                  style={{
                    border: "1px solid var(--border)",
                    borderRadius: 6,
                    padding: "0.75rem",
                    background: "var(--bg)",
                  }}
                >
                  <div className="row-between" style={{ flexWrap: "wrap", gap: 8, marginBottom: 8 }}>
                    <div>
                      <b>{catalogData.catalog_name}</b>{" "}
                      {catalogData.signature_status === "publisher_signed" ? (
                        <span className="badge b-ok" title={catalogData.signature_detail}>
                          <ShieldCheck size={11} /> Verified Catalog
                        </span>
                      ) : (
                        <span className="badge b-warn" title={catalogData.signature_detail}>
                          <ShieldAlert size={11} /> {catalogData.signature_status}
                        </span>
                      )}
                      {catalogData.maintainer && (
                        <span className="muted" style={{ fontSize: "0.76rem", marginLeft: 8 }}>
                          by {catalogData.maintainer}
                        </span>
                      )}
                      {catalogData.description && (
                        <div className="muted" style={{ fontSize: "0.76rem", marginTop: 2 }}>
                          {catalogData.description}
                        </div>
                      )}
                    </div>
                    <input
                      type="text"
                      placeholder="Filter packs..."
                      value={catalogFilter}
                      onChange={(e) => setCatalogFilter(e.target.value)}
                      style={{ maxWidth: 200, fontSize: "0.78rem" }}
                    />
                  </div>

                  {filteredCatalogPacks.length === 0 ? (
                    <div className="muted" style={{ fontSize: "0.78rem" }}>
                      No packs match your filter in this catalog.
                    </div>
                  ) : (
                    <div style={{ display: "grid", gap: 8 }}>
                      {filteredCatalogPacks.map((entry) => (
                        <div
                          key={`${entry.pack_id}-${entry.version}`}
                          style={{
                            border: "1px solid var(--border)",
                            borderRadius: 6,
                            padding: "0.6rem 0.75rem",
                          }}
                        >
                          <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                            <div>
                              <b>{entry.name}</b> <span className="tag">v{entry.version}</span>{" "}
                              {entry.key_id ? (
                                entry.publisher_trusted ? (
                                  <span className="badge b-ok" title={`Pinned key ${entry.key_id}`}>
                                    <ShieldCheck size={11} /> Trusted Key
                                  </span>
                                ) : (
                                  <span className="badge b-warn" title={`Unpinned key ${entry.key_id}`}>
                                    <ShieldAlert size={11} /> {entry.key_id}
                                  </span>
                                )
                              ) : (
                                <span className="tag">unsigned</span>
                              )}
                              {entry.core_compatible === false && (
                                <span
                                  className="badge b-warn"
                                  style={{ marginLeft: 6 }}
                                  title={
                                    entry.core_compatibility_error ||
                                    `Requires Core >= v${entry.min_core_version}`
                                  }
                                >
                                  Requires Core &gt;= v{entry.min_core_version}
                                </span>
                              )}
                              {entry.update_available ? (
                                <span
                                  className="badge b-ok"
                                  style={{ marginLeft: 6 }}
                                  title={`Upgrade from v${entry.installed_version} to v${entry.version}`}
                                >
                                  Update Available: v{entry.installed_version} → v{entry.version}
                                </span>
                              ) : (
                                entry.already_installed && (
                                  <span className="tag" style={{ marginLeft: 6 }}>
                                    installed ({entry.installed_version || entry.installed_source})
                                  </span>
                                )
                              )}
                            </div>
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                className="sm"
                                disabled={inspecting}
                                onClick={() => inspectFromUrl(entry.download_url, entry.sha256)}
                              >
                                <Search size={12} /> Inspect
                              </button>
                              <button
                                className="primary sm"
                                disabled={
                                  installingUrl === entry.download_url ||
                                  entry.installed_source === "entrypoint" ||
                                  entry.core_compatible === false
                                }
                                title={
                                  entry.core_compatible === false
                                    ? entry.core_compatibility_error ||
                                      `Requires Core >= v${entry.min_core_version}`
                                    : undefined
                                }
                                onClick={() => installCatalogEntry(entry)}
                              >
                                <Download size={12} />{" "}
                                {installingUrl === entry.download_url
                                  ? "Installing..."
                                  : entry.update_available
                                    ? `Update to v${entry.version}`
                                    : entry.already_installed
                                      ? "Reinstall"
                                      : "Install"}
                              </button>
                            </div>
                          </div>
                          {entry.description && (
                            <div className="muted" style={{ fontSize: "0.78rem", marginTop: 4 }}>
                              {entry.description}
                            </div>
                          )}
                          <div
                            className="row"
                            style={{ gap: 6, flexWrap: "wrap", marginTop: 6, fontSize: "0.74rem" }}
                          >
                            {entry.author && <span className="muted">Author: {entry.author}</span>}
                            {entry.sha256 && (
                              <span className="muted">
                                SHA-256: <code>{entry.sha256.slice(0, 12)}…</code>
                              </span>
                            )}
                            {entry.tags.map((t) => (
                              <span className="tag" key={t}>
                                #{t}
                              </span>
                            ))}
                            {entry.homepage && /^https?:\/\//i.test(entry.homepage) && (
                              <a
                                href={entry.homepage}
                                target="_blank"
                                rel="noreferrer"
                                style={{ display: "inline-flex", alignItems: "center", gap: 3 }}
                              >
                                <ExternalLink size={11} /> Homepage
                              </a>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {inspecting && <div className="muted" style={{ marginTop: 6 }}>Inspecting and verifying archive…</div>}

          {inspectReport && (
            <div
              style={{
                border: `1px solid ${inspectReport.ok ? "var(--accent)" : "var(--danger, #e55)"}`,
                borderRadius: 6,
                padding: "0.75rem",
                marginTop: "0.6rem",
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
                  {inspectReport.core_compatible === false && (
                    <span className="badge b-warn" style={{ marginLeft: 6 }}>
                      Requires Core &gt;= v{inspectReport.min_core_version}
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

              {inspectReport.source_url && (
                <div className="muted" style={{ fontSize: "0.74rem", marginTop: 4 }}>
                  Source URL: <code>{inspectReport.source_url}</code>
                  {inspectReport.archive_sha256 && (
                    <span style={{ marginLeft: 8 }}>
                      • SHA-256: <code>{inspectReport.archive_sha256.slice(0, 16)}…</code>
                    </span>
                  )}
                </div>
              )}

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

      {isAdmin && justInstalledPack && !quickSetupPackIds && (
        <div
          className="card"
          style={{
            borderColor: "var(--ok, #3fb950)",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 10,
            flexWrap: "wrap",
          }}
        >
          <div style={{ fontSize: "0.84rem" }}>
            <CheckCircle
              size={15}
              style={{ color: "var(--ok, #3fb950)", verticalAlign: "middle", marginRight: 6 }}
            />
            Installed <b>{justInstalledPack.pack_id}</b>
            {justInstalledPack.version && (
              <>
                {" "}
                <span className="tag">v{justInstalledPack.version}</span>
              </>
            )}
            . Ready to configure credentials, starter recipes, or companion configs?
          </div>
          <div className="row" style={{ gap: 6 }}>
            <button
              id="just-installed-quick-setup-btn"
              className="primary sm"
              onClick={() => {
                setQuickSetupPackIds([justInstalledPack.pack_id]);
                setJustInstalledPack(null);
              }}
            >
              <Sparkles size={12} /> Run Quick Setup
            </button>
            <button className="sm" onClick={() => setJustInstalledPack(null)}>
              Dismiss
            </button>
          </div>
        </div>
      )}

      {isAdmin && quickSetupPackIds && (
        <PostInstallSetupPanel
          packIds={quickSetupPackIds}
          notify={notify}
          onApplied={async () => {
            await load();
            await onPacksChanged?.();
          }}
          onClose={() => setQuickSetupPackIds(null)}
        />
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
              {isAdmin && (
                <div className="row" style={{ gap: 6 }}>
                  <button
                    className="sm"
                    title="Configure credentials, starter recipes, and client companions for this pack"
                    onClick={() => {
                      setQuickSetupPackIds([pack.pack_id]);
                      setJustInstalledPack(null);
                    }}
                  >
                    <Sparkles size={12} /> Quick Setup
                  </button>
                  {pack.source === "directory" && pack.rollback_available && (
                    <button
                      className="sm"
                      disabled={rollingBackPackId === pack.pack_id}
                      title={
                        pack.rollback_version
                          ? `Restore previous v${pack.rollback_version} snapshot and hot-reload`
                          : "Restore previous saved snapshot and hot-reload"
                      }
                      onClick={() => rollbackPack(pack)}
                    >
                      <RotateCcw size={12} />{" "}
                      {rollingBackPackId === pack.pack_id
                        ? "Rolling back..."
                        : pack.rollback_version
                          ? `Rollback to v${pack.rollback_version}`
                          : "Rollback"}
                    </button>
                  )}
                  {pack.source === "directory" && (
                    <button
                      className="sm danger"
                      title="Remove this directory/.ebpack pack from disk and reload"
                      onClick={() => uninstallPack(pack)}
                    >
                      <Trash2 size={12} /> Uninstall
                    </button>
                  )}
                </div>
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
