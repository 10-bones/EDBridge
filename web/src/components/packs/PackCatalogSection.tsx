import React from "react";
import { Download, ExternalLink, Globe, Search, ShieldAlert, ShieldCheck } from "lucide-react";
import type { PackCatalogEntry, PackCatalogResponse } from "../../api";

interface Props {
  catalogUrlInput: string;
  catalogUrls: string[];
  catalogData: PackCatalogResponse | null;
  catalogError?: string;
  catalogFilter: string;
  filteredCatalogPacks: PackCatalogEntry[];
  fetchingCatalog: boolean;
  inspecting: boolean;
  installingUrl: string | null;
  onChangeCatalogUrl: (url: string) => void;
  onChangeCatalogFilter: (filter: string) => void;
  onFetchCatalog: (overrideUrl?: string) => void;
  onInspectUrl: (url: string, sha256?: string) => void;
  onInstallEntry: (entry: PackCatalogEntry) => void;
}

export const PackCatalogSection: React.FC<Props> = ({
  catalogUrlInput,
  catalogUrls,
  catalogData,
  catalogError,
  catalogFilter,
  filteredCatalogPacks,
  fetchingCatalog,
  inspecting,
  installingUrl,
  onChangeCatalogUrl,
  onChangeCatalogFilter,
  onFetchCatalog,
  onInspectUrl,
  onInstallEntry,
}) => (
  <div style={{ display: "grid", gap: 10 }}>
    <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
      <input
        type="url"
        placeholder="https://example.org/pack-index.json"
        value={catalogUrlInput}
        onChange={(e) => onChangeCatalogUrl(e.target.value)}
        style={{ flex: "1 1 320px" }}
      />
      <button
        className="primary sm"
        disabled={fetchingCatalog || !catalogUrlInput.trim()}
        onClick={() => onFetchCatalog()}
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
              onChangeCatalogUrl(u);
              onFetchCatalog(u);
            }}
          >
            {u}
          </button>
        ))}
      </div>
    )}

    {catalogError && (
      <div className="warn-box row-between" role="alert" style={{ gap: 8, flexWrap: "wrap" }}>
        <span>Catalog fetch failed: {catalogError}</span>
        <button
          className="sm"
          disabled={fetchingCatalog || !catalogUrlInput.trim()}
          onClick={() => onFetchCatalog()}
        >
          Retry
        </button>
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
            onChange={(e) => onChangeCatalogFilter(e.target.value)}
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
                      onClick={() => onInspectUrl(entry.download_url, entry.sha256)}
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
                      onClick={() => onInstallEntry(entry)}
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
);
