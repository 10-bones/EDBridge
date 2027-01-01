import React, { useEffect, useRef, useState } from "react";
import {
  CheckCircle,
  Download,
  ExternalLink,
  Globe,
  Link2,
  Package,
  Search,
  ShieldCheck,
  Sparkles,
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
import { InstalledPackCard } from "./packs/InstalledPackCard";
import { PackCatalogSection } from "./packs/PackCatalogSection";
import { PackInspectCard } from "./packs/PackInspectCard";
import { CompanionConfigModal, RecipePreviewModal } from "./packs/PackModals";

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
  const [catalogError, setCatalogError] = useState<string>("");
  const [installingUrl, setInstallingUrl] = useState<string | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [rollingBackPackId, setRollingBackPackId] = useState<string | null>(null);
  const [uninstallingPackId, setUninstallingPackId] = useState<string | null>(null);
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
    setCatalogError("");
    try {
      const res = await api<PackCatalogResponse>("/api/v1/packs/catalog", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      setCatalogData(res);
      setCatalogError("");
      if (!silent) {
        notify(`Loaded catalog '${res.catalog_name}' (${res.packs.length} packs)`);
      }
    } catch (err: any) {
      setCatalogError(err?.message || "Failed to load catalog");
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
    setUninstallingPackId(pack.pack_id);
    try {
      await api(`/api/v1/packs/${encodeURIComponent(pack.pack_id)}`, { method: "DELETE" });
      notify(`Uninstalled pack '${pack.pack_id}'`);
      setQuickSetupPackIds((prev) => (prev?.includes(pack.pack_id) ? null : prev));
      setJustInstalledPack((prev) => (prev?.pack_id === pack.pack_id ? null : prev));
      await load();
      await onPacksChanged?.();
    } catch (err: any) {
      notify(`Uninstall failed: ${err.message}`, true);
    } finally {
      setUninstallingPackId(null);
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
      setTimeout(() => URL.revokeObjectURL(url), 1000);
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
    setTimeout(() => URL.revokeObjectURL(url), 1000);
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
            {updateStatus.core.release_url &&
              /^https?:\/\//i.test(updateStatus.core.release_url) && (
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
            <PackCatalogSection
              catalogUrlInput={catalogUrlInput}
              catalogUrls={catalogUrls}
              catalogData={catalogData}
              catalogError={catalogError}
              catalogFilter={catalogFilter}
              filteredCatalogPacks={filteredCatalogPacks}
              fetchingCatalog={fetchingCatalog}
              inspecting={inspecting}
              installingUrl={installingUrl}
              onChangeCatalogUrl={setCatalogUrlInput}
              onChangeCatalogFilter={setCatalogFilter}
              onFetchCatalog={(u) => void fetchCatalog(u)}
              onInspectUrl={(url, sha) => void inspectFromUrl(url, sha)}
              onInstallEntry={(entry) => void installCatalogEntry(entry)}
            />
          )}

          {inspecting && <div className="muted" style={{ marginTop: 6 }}>Inspecting and verifying archive…</div>}

          {inspectReport && (
            <PackInspectCard
              inspectReport={inspectReport}
              overwriteInstall={overwriteInstall}
              installing={installing}
              onChangeOverwrite={setOverwriteInstall}
              onInstall={() => void installSelectedArchive()}
              onClear={() => {
                setSelectedFile(null);
                setInspectReport(null);
                if (fileInputRef.current) fileInputRef.current.value = "";
              }}
            />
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
          <InstalledPackCard
            key={pack.pack_id}
            pack={pack}
            isAdmin={isAdmin}
            canPreviewRecipes={canPreviewRecipes}
            rollingBack={rollingBackPackId === pack.pack_id}
            uninstalling={uninstallingPackId === pack.pack_id}
            onOpenQuickSetup={(packId) => {
              setQuickSetupPackIds([packId]);
              setJustInstalledPack(null);
            }}
            onRollback={(p) => void rollbackPack(p)}
            onUninstall={(p) => void uninstallPack(p)}
            onOpenRecipePreview={(packId, recipeId) => void openRecipePreview(packId, recipeId)}
            onDownloadCompanion={(packId, compId, fname) =>
              void downloadCompanion(packId, compId, fname)
            }
            onGenerateConfig={(packId, compId, name) => void generateConfig(packId, compId, name)}
          />
        ))
      )}

      {recipeModal && (
        <RecipePreviewModal
          recipeModal={recipeModal}
          isAdmin={isAdmin}
          destinations={destinations}
          recipeDestId={recipeDestId}
          recipeOverwrite={recipeOverwrite}
          applyingRecipe={applyingRecipe}
          onChangeDestId={setRecipeDestId}
          onChangeOverwrite={setRecipeOverwrite}
          onApply={() => void applyRecipe()}
          onClose={() => setRecipeModal(null)}
        />
      )}

      {configModal && (
        <CompanionConfigModal
          configModal={configModal}
          onCopy={async () => {
            try {
              if (!navigator.clipboard?.writeText) {
                throw new Error("Clipboard API unavailable in this browser context");
              }
              await navigator.clipboard.writeText(configModal.content);
              notify("Copied config snippet to clipboard");
            } catch (err: any) {
              notify(`Copy failed: ${err?.message || "unable to access clipboard"}`, true);
            }
          }}
          onDownload={() => downloadTextFile(configModal.filename, configModal.content)}
          onClose={() => setConfigModal(null)}
        />
      )}
    </div>
  );
};
