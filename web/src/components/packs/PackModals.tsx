import React from "react";
import { BookOpen, CheckCircle, Copy, Download } from "lucide-react";
import type { PackRecipePreview } from "../../api";

interface RecipeModalProps {
  recipeModal: PackRecipePreview;
  isAdmin: boolean;
  destinations: string[];
  recipeDestId: string;
  recipeOverwrite: boolean;
  applyingRecipe: boolean;
  onChangeDestId: (destId: string) => void;
  onChangeOverwrite: (checked: boolean) => void;
  onApply: () => void;
  onClose: () => void;
}

export const RecipePreviewModal: React.FC<RecipeModalProps> = ({
  recipeModal,
  isAdmin,
  destinations,
  recipeDestId,
  recipeOverwrite,
  applyingRecipe,
  onChangeDestId,
  onChangeOverwrite,
  onApply,
  onClose,
}) => (
  <div className="card" style={{ borderColor: "var(--accent)" }}>
    <div className="row-between" style={{ marginBottom: "0.5rem" }}>
      <h2 style={{ margin: 0 }}>
        <BookOpen size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
        Starter Recipe: {recipeModal.name} (<code>{recipeModal.recipe_id}</code>)
      </h2>
      <button className="sm" onClick={onClose}>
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
                onChange={(e) => onChangeDestId(e.target.value)}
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
              onChange={(e) => onChangeOverwrite(e.target.checked)}
            />
            Overwrite existing IDs
          </label>
        </div>
        <button className="primary sm" disabled={applyingRecipe} onClick={onApply}>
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
);

interface ConfigModalProps {
  configModal: {
    title: string;
    filename: string;
    content: string;
    hasToken: boolean;
  };
  onCopy: () => void;
  onDownload: () => void;
  onClose: () => void;
}

export const CompanionConfigModal: React.FC<ConfigModalProps> = ({
  configModal,
  onCopy,
  onDownload,
  onClose,
}) => (
  <div className="card" style={{ borderColor: "var(--accent)" }}>
    <div className="row-between" style={{ marginBottom: "0.5rem" }}>
      <h2 style={{ margin: 0 }}>
        <CheckCircle size={15} style={{ verticalAlign: "middle", marginRight: 6 }} />
        {configModal.title} — <code>{configModal.filename}</code>
      </h2>
      <div className="row" style={{ gap: 6 }}>
        <button className="sm" onClick={onCopy}>
          <Copy size={12} /> Copy
        </button>
        <button className="primary sm" onClick={onDownload}>
          <Download size={12} /> Save File
        </button>
        <button className="sm" onClick={onClose}>
          Close
        </button>
      </div>
    </div>
    {!configModal.hasToken && (
      <div className="warn-box" style={{ marginBottom: "0.5rem", fontSize: "0.78rem" }}>
        No ingest token was configured yet for this target. Set an ingest token on the target or
        paste one into <code>ingest_token</code> below.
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
);
