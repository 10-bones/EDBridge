import React from "react";
import { ShieldAlert, ShieldCheck, Upload } from "lucide-react";
import type { PackInspectReport } from "../../api";

interface Props {
  inspectReport: PackInspectReport;
  overwriteInstall: boolean;
  installing: boolean;
  onChangeOverwrite: (checked: boolean) => void;
  onInstall: () => void;
  onClear: () => void;
}

export const PackInspectCard: React.FC<Props> = ({
  inspectReport,
  overwriteInstall,
  installing,
  onChangeOverwrite,
  onInstall,
  onClear,
}) => (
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
        {inspectReport.already_installed && inspectReport.installed_source !== "entrypoint" && (
          <label style={{ fontSize: "0.78rem", display: "flex", gap: 4 }}>
            <input
              type="checkbox"
              checked={overwriteInstall}
              onChange={(e) => onChangeOverwrite(e.target.checked)}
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
          onClick={onInstall}
        >
          <Upload size={12} /> {installing ? "Installing..." : "Install & Activate"}
        </button>
        <button className="sm" onClick={onClear}>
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
);
