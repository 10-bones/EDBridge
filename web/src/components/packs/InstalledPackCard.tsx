import React from "react";
import {
  BookOpen,
  Download,
  FileCode,
  Globe,
  Play,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
} from "lucide-react";
import type { BridgePackSummary } from "../../api";

interface Props {
  pack: BridgePackSummary;
  isAdmin: boolean;
  canPreviewRecipes: boolean;
  rollingBack: boolean;
  uninstalling: boolean;
  onOpenQuickSetup: (packId: string) => void;
  onRollback: (pack: BridgePackSummary) => void;
  onUninstall: (pack: BridgePackSummary) => void;
  onOpenRecipePreview: (packId: string, recipeId: string) => void;
  onDownloadCompanion: (packId: string, companionId: string, filename: string) => void;
  onGenerateConfig: (packId: string, companionId: string, name: string) => void;
}

export const InstalledPackCard: React.FC<Props> = ({
  pack,
  isAdmin,
  canPreviewRecipes,
  rollingBack,
  uninstalling,
  onOpenQuickSetup,
  onRollback,
  onUninstall,
  onOpenRecipePreview,
  onDownloadCompanion,
  onGenerateConfig,
}) => (
  <div className="card">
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
            onClick={() => onOpenQuickSetup(pack.pack_id)}
          >
            <Sparkles size={12} /> Quick Setup
          </button>
          {pack.source === "directory" && pack.rollback_available && (
            <button
              className="sm"
              disabled={rollingBack}
              title={
                pack.rollback_version
                  ? `Restore previous v${pack.rollback_version} snapshot and hot-reload`
                  : "Restore previous saved snapshot and hot-reload"
              }
              onClick={() => onRollback(pack)}
            >
              <RotateCcw size={12} />{" "}
              {rollingBack
                ? "Rolling back..."
                : pack.rollback_version
                  ? `Rollback to v${pack.rollback_version}`
                  : "Rollback"}
            </button>
          )}
          {pack.source === "directory" && (
            <button
              className="sm danger"
              disabled={uninstalling || rollingBack}
              title="Remove this directory/.ebpack pack from disk and reload"
              onClick={() => onUninstall(pack)}
            >
              <Trash2 size={12} /> {uninstalling ? "Uninstalling..." : "Uninstall"}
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
                  onClick={() => onOpenRecipePreview(pack.pack_id, rec.recipe_id)}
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
                  onClick={() => onDownloadCompanion(pack.pack_id, comp.companion_id, comp.filename)}
                >
                  <Download size={12} /> Download {comp.filename || "Archive"}
                </button>
                <button
                  className="sm"
                  onClick={() => onGenerateConfig(pack.pack_id, comp.companion_id, comp.name)}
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
);
