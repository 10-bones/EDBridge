import React, { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle,
  Download,
  Globe,
  Package,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Upload,
} from "lucide-react";
import {
  api,
  type PackBatchInstallResponse,
  type PackCatalogEntry,
  type PackCatalogResponse,
} from "../api";
import { PostInstallSetupPanel } from "./PostInstallSetupPanel";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  onComplete: (targetPage?: "dashboard" | "packs") => void | Promise<void>;
}

export const PackOnboardingView: React.FC<Props> = ({ notify, onComplete }) => {
  const [catalogUrl, setCatalogUrl] = useState("");
  const [catalogUrls, setCatalogUrls] = useState<string[]>([]);
  const [officialKey, setOfficialKey] = useState<{
    publisher: string;
    key_id: string;
    trusted: boolean;
  } | null>(null);
  const [trustOfficialChecked, setTrustOfficialChecked] = useState(false);
  const [trustingNow, setTrustingNow] = useState(false);

  const [loadingCatalog, setLoadingCatalog] = useState(true);
  const [catalogError, setCatalogError] = useState("");
  const [catalogData, setCatalogData] = useState<PackCatalogResponse | null>(null);
  const [selectedUrls, setSelectedUrls] = useState<Record<string, boolean>>({});

  const [installing, setInstalling] = useState(false);
  const [skipping, setSkipping] = useState(false);
  const [installSummary, setInstallSummary] = useState<PackBatchInstallResponse | null>(null);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [uploadingLocal, setUploadingLocal] = useState(false);

  const fetchCatalog = async (urlToLoad: string) => {
    const clean = urlToLoad.trim();
    if (!clean) {
      setLoadingCatalog(false);
      return;
    }
    setLoadingCatalog(true);
    setCatalogError("");
    setSelectedUrls({});
    try {
      const res = await api<PackCatalogResponse>("/api/v1/packs/catalog", {
        method: "POST",
        body: JSON.stringify({ url: clean }),
      });
      setCatalogData(res);
    } catch (err: any) {
      setCatalogData(null);
      setCatalogError(err?.message || "Could not reach pack catalog.");
    } finally {
      setLoadingCatalog(false);
    }
  };

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const meta = await api<{
          pack_catalog_urls?: string[];
          official_publisher_key?: { publisher: string; key_id: string; trusted: boolean };
        }>("/api/v1/packs");
        if (!active) return;
        const urls = meta.pack_catalog_urls || [];
        setCatalogUrls(urls);
        if (meta.official_publisher_key) {
          setOfficialKey(meta.official_publisher_key);
        }
        if (urls.length > 0) {
          setCatalogUrl(urls[0]);
          await fetchCatalog(urls[0]);
        } else {
          setLoadingCatalog(false);
        }
      } catch (err: any) {
        if (!active) return;
        setCatalogError(err?.message || "Failed loading pack store configuration.");
        setLoadingCatalog(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const toggleSelect = (entry: PackCatalogEntry) => {
    setSelectedUrls((prev) => ({
      ...prev,
      [entry.download_url]: !prev[entry.download_url],
    }));
  };

  const selectedEntries = (catalogData?.packs || []).filter(
    (entry) => Boolean(selectedUrls[entry.download_url]),
  );

  const trustOfficialKeyNow = async () => {
    setTrustingNow(true);
    try {
      const res = await api<{ key_id: string; publisher: string }>(
        "/api/v1/security/trust-official-key",
        { method: "POST" },
      );
      setOfficialKey({ publisher: res.publisher, key_id: res.key_id, trusted: true });
      setTrustOfficialChecked(false);
      notify(`Trusted ${res.publisher} signing key (${res.key_id})`);
      if (catalogUrl.trim()) {
        await fetchCatalog(catalogUrl);
      }
    } catch (err: any) {
      notify(`Failed to trust official key: ${err.message}`, true);
    } finally {
      setTrustingNow(false);
    }
  };

  const installSelected = async () => {
    if (selectedEntries.length === 0) return;
    setInstalling(true);
    try {
      const res = await api<PackBatchInstallResponse>("/api/v1/packs/install-batch", {
        method: "POST",
        body: JSON.stringify({
          trust_official_key: Boolean(officialKey && !officialKey.trusted && trustOfficialChecked),
          overwrite: true,
          items: selectedEntries.map((e) => ({
            url: e.download_url,
            sha256: e.sha256 || "",
            pack_id: e.pack_id,
          })),
        }),
      });
      setInstallSummary(res);
      if (res.installed_count > 0 && res.failed_count === 0) {
        notify(`Installed ${res.installed_count} Bridge Pack(s) and reloaded live`);
      } else if (res.installed_count > 0) {
        notify(
          `Installed ${res.installed_count} pack(s), ${res.failed_count} failed — review details below`,
          true,
        );
      } else {
        notify("Selected pack installation failed — see details below", true);
      }
    } catch (err: any) {
      notify(`Pack installation failed: ${err.message}`, true);
    } finally {
      setInstalling(false);
    }
  };

  const handleLocalUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setUploadingLocal(true);
    try {
      const headers: Record<string, string> = {};
      const token = localStorage.getItem("edbridge_api_token");
      if (token) headers["Authorization"] = `Bearer ${token}`;

      const form = new FormData();
      form.append("file", file);
      form.append("overwrite", "true");
      const res = await fetch("/api/v1/packs/install", {
        method: "POST",
        headers,
        body: form,
        credentials: "same-origin",
      });
      const text = await res.text();
      const data = text ? JSON.parse(text) : {};
      if (!res.ok) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      notify(`Installed '${data.pack_id}' v${data.version} from local archive`);
      setInstallSummary({
        ok: true,
        installed_count: 1,
        failed_count: 0,
        trusted_official_key: false,
        trusted_official_key_added: false,
        results: [
          {
            ok: true,
            pack_id: data.pack_id || file.name,
            version: data.version || "",
            signature_status: data.signature_status || "",
            source_url: file.name,
          },
        ],
        packs: [],
        packs_onboarding_dismissed: false,
        packs_onboarding_needed: false,
      });
    } catch (err: any) {
      notify(`Local install failed: ${err.message}`, true);
    } finally {
      setUploadingLocal(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const skipCoreOnly = async () => {
    setSkipping(true);
    try {
      await api("/api/v1/packs/onboarding/dismiss", {
        method: "POST",
        body: JSON.stringify({ dismissed: true }),
      });
      notify("Continuing with Core only — you can install Bridge Packs anytime under Packs & Clients");
      await onComplete("dashboard");
    } catch (err: any) {
      notify(`Could not dismiss onboarding: ${err.message}`, true);
    } finally {
      setSkipping(false);
    }
  };

  return (
    <div
      className="center-wrap"
      style={{ padding: "2rem 1rem", alignItems: "flex-start", overflowY: "auto" }}
    >
      <div className="card" style={{ maxWidth: 820, width: "100%", margin: "0 auto" }}>
        <div className="row-between" style={{ gap: 12, flexWrap: "wrap", marginBottom: "0.75rem" }}>
          <div>
            <h1 style={{ margin: 0, fontSize: "1.35rem", display: "flex", alignItems: "center", gap: 8 }}>
              <Package size={20} color="var(--accent)" />
              Welcome — Choose Your Bridge Packs
            </h1>
            <p className="muted" style={{ margin: "0.35rem 0 0", fontSize: "0.84rem" }}>
              Core is running with universal notification connectors. Install one or more domain
              Bridge Packs below to add plugins, dashboards, AI skills, and client companions — or
              skip to run Core standalone.
            </p>
          </div>
          {!installSummary && (
            <button
              id="onboarding-skip-btn"
              className="sm"
              disabled={skipping || installing}
              onClick={skipCoreOnly}
            >
              {skipping ? "Saving..." : "Skip — Use Core Only"}
            </button>
          )}
        </div>

        {installSummary ? (
          <div style={{ display: "grid", gap: 12 }}>
            <div
              style={{
                border: "1px solid var(--border)",
                borderRadius: 8,
                padding: "0.85rem",
                background: "var(--bg)",
              }}
            >
              <div style={{ fontWeight: 600, marginBottom: 8 }}>
                Installation Complete ({installSummary.installed_count} installed
                {installSummary.failed_count > 0 ? `, ${installSummary.failed_count} failed` : ""})
              </div>
              <div style={{ display: "grid", gap: 6 }}>
                {installSummary.results.map((r, i) => (
                  <div
                    key={`${r.source_url}-${i}`}
                    className="row-between"
                    style={{
                      padding: "0.45rem 0.6rem",
                      borderRadius: 6,
                      border: "1px solid var(--border)",
                      fontSize: "0.82rem",
                    }}
                  >
                    <span className="row" style={{ gap: 6 }}>
                      {r.ok ? (
                        <CheckCircle size={14} style={{ color: "var(--ok, #3fb950)" }} />
                      ) : (
                        <AlertTriangle size={14} style={{ color: "var(--danger, #e55)" }} />
                      )}
                      <b>{r.pack_id || r.source_url}</b>
                      {r.version && <span className="tag">v{r.version}</span>}
                      {r.signature_status && <span className="tag">{r.signature_status}</span>}
                    </span>
                    {r.error && (
                      <span style={{ color: "var(--danger, #e55)", fontSize: "0.78rem" }}>
                        {r.error}
                      </span>
                    )}
                  </div>
                ))}
              </div>
            </div>
            {installSummary.installed_count > 0 && (
              <PostInstallSetupPanel
                packIds={installSummary.results
                  .filter((r) => r.ok && Boolean(r.pack_id))
                  .map((r) => r.pack_id)}
                notify={notify}
                compact
              />
            )}
            <div className="row" style={{ gap: 8, justifyContent: "flex-end", flexWrap: "wrap" }}>
              {installSummary.failed_count > 0 && (
                <button className="sm" onClick={() => setInstallSummary(null)}>
                  Back to Pack Selection
                </button>
              )}
              {installSummary.installed_count > 0 ? (
                <>
                  <button className="sm" onClick={() => onComplete("packs")}>
                    <Package size={13} /> Open Packs &amp; Clients
                  </button>
                  <button className="primary" onClick={() => onComplete("dashboard")}>
                    Continue to Dashboard <ArrowRight size={14} />
                  </button>
                </>
              ) : (
                <button className="sm" disabled={skipping} onClick={skipCoreOnly}>
                  {skipping ? "Saving..." : "Skip — Use Core Only"}
                </button>
              )}
            </div>
          </div>
        ) : (
          <div style={{ display: "grid", gap: 12 }}>
            {officialKey && (
              <div
                className="row-between"
                style={{
                  gap: 10,
                  flexWrap: "wrap",
                  padding: "0.6rem 0.75rem",
                  borderRadius: 6,
                  border: "1px solid var(--border)",
                  background: "var(--bg)",
                  fontSize: "0.8rem",
                }}
              >
                {officialKey.trusted ? (
                  <span className="row" style={{ gap: 6 }}>
                    <ShieldCheck size={15} style={{ color: "var(--ok, #3fb950)" }} />
                    <span>
                      <b>{officialKey.publisher}</b> signing key trusted (
                      <code>{officialKey.key_id}</code>)
                    </span>
                  </span>
                ) : (
                  <>
                    <label
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 8,
                        cursor: "pointer",
                        flex: "1 1 360px",
                      }}
                    >
                      <input
                        id="onboarding-trust-official-checkbox"
                        type="checkbox"
                        checked={trustOfficialChecked}
                        onChange={(e) => setTrustOfficialChecked(e.target.checked)}
                      />
                      <span>
                        Opt-in: trust the <b>{officialKey.publisher}</b> Ed25519 signing key (
                        <code>{officialKey.key_id}</code>) when installing official packs
                      </span>
                    </label>
                    <button
                      id="onboarding-trust-now-btn"
                      className="sm"
                      disabled={trustingNow}
                      onClick={trustOfficialKeyNow}
                    >
                      <ShieldCheck size={12} /> {trustingNow ? "Trusting..." : "Trust Key Now"}
                    </button>
                  </>
                )}
              </div>
            )}

            <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
              <input
                type="url"
                placeholder="https://example.org/pack-index.json"
                value={catalogUrl}
                onChange={(e) => setCatalogUrl(e.target.value)}
                style={{ flex: "1 1 320px", fontSize: "0.82rem" }}
              />
              <button
                className="sm"
                disabled={loadingCatalog || !catalogUrl.trim()}
                onClick={() => fetchCatalog(catalogUrl)}
              >
                <RefreshCw size={12} /> {loadingCatalog ? "Loading..." : "Load Catalog"}
              </button>
            </div>

            {catalogUrls.length > 1 && (
              <div className="row" style={{ gap: 6, flexWrap: "wrap", fontSize: "0.75rem" }}>
                <span className="muted">Catalogs:</span>
                {catalogUrls.map((u) => (
                  <button
                    key={u}
                    className="sm"
                    onClick={() => {
                      setCatalogUrl(u);
                      void fetchCatalog(u);
                    }}
                  >
                    {u}
                  </button>
                ))}
              </div>
            )}

            {loadingCatalog && (
              <div className="muted" style={{ padding: "1.2rem 0", textAlign: "center" }}>
                Fetching Bridge Pack catalog...
              </div>
            )}

            {!loadingCatalog && catalogError && (
              <div
                style={{
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                  padding: "0.75rem",
                  background: "var(--bg)",
                  fontSize: "0.82rem",
                }}
              >
                <div style={{ fontWeight: 600, marginBottom: 4 }}>
                  <AlertTriangle size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />
                  Catalog unavailable offline or blocked by network policy
                </div>
                <div className="muted" style={{ marginBottom: 6 }}>
                  {catalogError}
                </div>
                <div className="muted" style={{ fontSize: "0.76rem" }}>
                  You can enter another catalog URL above, upload a local <code>.ebpack</code>{" "}
                  archive below, or skip and use Core standalone.
                </div>
              </div>
            )}

            {!loadingCatalog && catalogData && (
              <div style={{ display: "grid", gap: 8 }}>
                <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                  <div style={{ fontSize: "0.84rem" }}>
                    <Globe size={13} style={{ verticalAlign: "middle", marginRight: 5 }} />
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
                  </div>
                  <span className="muted" style={{ fontSize: "0.76rem" }}>
                    Select one or more packs to install
                  </span>
                </div>

                {catalogData.packs.length === 0 ? (
                  <div className="muted" style={{ fontSize: "0.82rem" }}>
                    This catalog currently lists no Bridge Packs.
                  </div>
                ) : (
                  <div style={{ display: "grid", gap: 8 }}>
                    {catalogData.packs.map((entry) => {
                      const incompatible = entry.core_compatible === false;
                      const checked = !incompatible && Boolean(selectedUrls[entry.download_url]);
                      return (
                        <label
                          key={`${entry.pack_id}-${entry.version}`}
                          style={{
                            display: "grid",
                            gap: 4,
                            padding: "0.7rem 0.85rem",
                            borderRadius: 8,
                            border: `1px solid ${checked ? "var(--accent)" : "var(--border)"}`,
                            background: "var(--bg)",
                            cursor: incompatible ? "not-allowed" : "pointer",
                            opacity: incompatible ? 0.75 : 1,
                          }}
                        >
                          <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                            <span className="row" style={{ gap: 8 }}>
                              <input
                                type="checkbox"
                                checked={checked}
                                disabled={incompatible}
                                onChange={() => toggleSelect(entry)}
                              />
                              <b>{entry.name}</b>
                              <span className="tag">v{entry.version}</span>
                              {incompatible && (
                                <span
                                  className="badge b-warn"
                                  title={
                                    entry.core_compatibility_error ||
                                    `Requires Core >= v${entry.min_core_version}`
                                  }
                                >
                                  Requires Core &gt;= v{entry.min_core_version}
                                </span>
                              )}
                              {entry.key_id ? (
                                entry.publisher_trusted ? (
                                  <span className="badge b-ok">
                                    <ShieldCheck size={11} /> Trusted Key
                                  </span>
                                ) : (
                                  <span className="badge b-warn">
                                    <ShieldAlert size={11} /> {entry.key_id}
                                  </span>
                                )
                              ) : (
                                <span className="tag">unsigned</span>
                              )}
                            </span>
                            <span className="muted" style={{ fontSize: "0.75rem" }}>
                              {entry.plugins.length} plugin(s)
                              {entry.companions.length > 0
                                ? ` · ${entry.companions.length} client companion(s)`
                                : ""}
                            </span>
                          </div>
                          {entry.description && (
                            <div className="muted" style={{ fontSize: "0.8rem", paddingLeft: 24 }}>
                              {entry.description}
                            </div>
                          )}
                          {entry.tags.length > 0 && (
                            <div
                              className="row"
                              style={{ gap: 5, flexWrap: "wrap", paddingLeft: 24, marginTop: 2 }}
                            >
                              {entry.tags.map((t) => (
                                <span key={t} className="tag" style={{ fontSize: "0.7rem" }}>
                                  #{t}
                                </span>
                              ))}
                            </div>
                          )}
                        </label>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            <div
              className="row-between"
              style={{
                gap: 10,
                flexWrap: "wrap",
                paddingTop: "0.65rem",
                borderTop: "1px solid var(--border)",
              }}
            >
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <Upload size={13} className="muted" />
                <span className="muted" style={{ fontSize: "0.78rem" }}>
                  Or install a local <code>.ebpack</code>:
                </span>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".ebpack,.zip"
                  disabled={uploadingLocal || installing}
                  onChange={handleLocalUpload}
                  style={{ fontSize: "0.76rem", maxWidth: 230 }}
                />
              </div>

              <button
                id="onboarding-install-selected-btn"
                className="primary"
                disabled={installing || selectedEntries.length === 0}
                onClick={installSelected}
              >
                <Download size={14} />{" "}
                {installing
                  ? "Installing..."
                  : selectedEntries.length > 0
                    ? `Install Selected Packs (${selectedEntries.length})`
                    : "Select Pack(s) to Install"}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
};
