import React, { useEffect, useState } from "react";
import {
  BookOpen,
  CheckCircle,
  Copy,
  Download,
  FileCode,
  KeyRound,
  Sliders,
  Sparkles,
  X,
} from "lucide-react";
import {
  api,
  type PackSetupApplyResponse,
  type PackSetupCompanionItem,
  type PackSetupContextResponse,
} from "../api";

interface Props {
  packIds: string[];
  notify: (msg: string, isErr?: boolean) => void;
  onApplied?: () => void | Promise<void>;
  onClose?: () => void;
  compact?: boolean;
}

export const PostInstallSetupPanel: React.FC<Props> = ({
  packIds,
  notify,
  onApplied,
  onClose,
  compact = false,
}) => {
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [context, setContext] = useState<PackSetupContextResponse | null>(null);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [selectedRecipes, setSelectedRecipes] = useState<Record<string, boolean>>({});
  const [destinationId, setDestinationId] = useState("");
  const [applying, setApplying] = useState(false);
  const [applyResult, setApplyResult] = useState<PackSetupApplyResponse | null>(null);
  const [configPreview, setConfigPreview] = useState<{
    title: string;
    filename: string;
    content: string;
    hasToken: boolean;
  } | null>(null);

  const packKey = packIds.join(",");

  useEffect(() => {
    let active = true;
    setLoading(true);
    setLoadError("");
    setApplyResult(null);
    setConfigPreview(null);
    const qs = packIds.length > 0 ? `?pack_ids=${encodeURIComponent(packIds.join(","))}` : "";
    api<PackSetupContextResponse>(`/api/v1/setup/pack-context${qs}`)
      .then((res) => {
        if (!active) return;
        setContext(res);
        const initialRecipes: Record<string, boolean> = {};
        for (const r of res.recipes || []) {
          if (!r.already_imported) {
            initialRecipes[`${r.pack_id}:${r.recipe_id}`] = true;
          }
        }
        setSelectedRecipes(initialRecipes);
        setDestinationId((res.existing_destinations || [])[0] || "");
      })
      .catch((err: any) => {
        if (!active) return;
        setLoadError(err?.message || "Failed loading post-install setup options.");
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [packKey]);

  const authHeaders = (): Record<string, string> => {
    const headers: Record<string, string> = {};
    const token = localStorage.getItem("edbridge_api_token");
    if (token) headers["Authorization"] = `Bearer ${token}`;
    return headers;
  };

  const toggleRecipe = (packId: string, recipeId: string) => {
    const k = `${packId}:${recipeId}`;
    setSelectedRecipes((prev) => ({ ...prev, [k]: !prev[k] }));
  };

  const chosenRecipes = (context?.recipes || []).filter(
    (r) => Boolean(selectedRecipes[`${r.pack_id}:${r.recipe_id}`]),
  );
  const nonEmptyAnswers: Record<string, string> = {};
  for (const [k, v] of Object.entries(answers)) {
    if (v.trim()) nonEmptyAnswers[k] = v.trim();
  }
  const hasAnythingToApply =
    Object.keys(nonEmptyAnswers).length > 0 || chosenRecipes.length > 0;
  const anySelectedRecipeNeedsDest = chosenRecipes.some((r) => r.needs_destination);
  const willCreateDiscordDest =
    Boolean(nonEmptyAnswers.discord_webhook) &&
    !(context?.existing_destinations || []).includes("discord_main");

  const applySetup = async () => {
    if (!hasAnythingToApply) return;
    setApplying(true);
    try {
      const res = await api<PackSetupApplyResponse>("/api/v1/setup/apply", {
        method: "POST",
        body: JSON.stringify({
          answers: nonEmptyAnswers,
          pack_ids: packIds.length > 0 ? packIds : undefined,
          recipes: chosenRecipes.map((r) => ({
            pack_id: r.pack_id,
            recipe_id: r.recipe_id,
            overwrite: false,
          })),
          destination_id: destinationId || undefined,
        }),
      });
      setApplyResult(res);
      setContext(res.context);
      setConfigPreview(null);
      // Clear sensitive field values from memory after persisting to .env
      setAnswers((prev) => {
        const next = { ...prev };
        for (const fld of res.context.setup_fields || []) {
          if (fld.secret) delete next[fld.key];
        }
        return next;
      });
      // Uncheck newly imported recipes so accidental re-apply is avoided
      setSelectedRecipes((prev) => {
        const next = { ...prev };
        for (const r of res.context.recipes || []) {
          if (r.already_imported) {
            next[`${r.pack_id}:${r.recipe_id}`] = false;
          }
        }
        return next;
      });
      if (res.effective_destination_id && !destinationId) {
        setDestinationId(res.effective_destination_id);
      }
      notify("Quick setup applied and configuration reloaded live");
      await onApplied?.();
    } catch (err: any) {
      notify(`Quick setup failed: ${err.message}`, true);
    } finally {
      setApplying(false);
    }
  };

  const downloadCompanion = async (comp: PackSetupCompanionItem) => {
    try {
      const res = await fetch(
        `/api/v1/packs/${encodeURIComponent(comp.pack_id)}/companions/${encodeURIComponent(
          comp.companion_id,
        )}/download`,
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
      a.download = comp.filename || `${comp.companion_id}.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      notify(
        sha
          ? `Downloaded ${comp.filename || comp.companion_id} (SHA-256: ${sha.slice(0, 12)}…)`
          : `Downloaded ${comp.filename || comp.companion_id}`,
      );
    } catch (err: any) {
      notify(`Download failed: ${err.message}`, true);
    }
  };

  const generateCompanionConfig = async (comp: PackSetupCompanionItem) => {
    try {
      const res = await api<{ filename: string; content: string; has_token: boolean }>(
        `/api/v1/packs/${encodeURIComponent(comp.pack_id)}/companions/${encodeURIComponent(
          comp.companion_id,
        )}/config`,
        { method: "POST", body: JSON.stringify({}) },
      );
      setConfigPreview({
        title: comp.name,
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

  if (loading) {
    return (
      <div
        className={compact ? undefined : "card"}
        style={
          compact
            ? {
                border: "1px solid var(--border)",
                borderRadius: 8,
                padding: "0.85rem",
                background: "var(--bg)",
              }
            : undefined
        }
      >
        <div className="muted" style={{ fontSize: "0.82rem" }}>
          Loading post-install setup options...
        </div>
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="warn-box" style={{ fontSize: "0.8rem" }}>
        Could not load post-install setup options: {loadError}
      </div>
    );
  }

  if (!context) return null;

  const packNames = context.packs.map((p) => p.name).join(", ");
  const hasContent =
    context.setup_fields.length > 0 ||
    context.recipes.length > 0 ||
    context.companions.length > 0;

  if (!hasContent) {
    return null;
  }

  const wrapperStyle: React.CSSProperties = compact
    ? {
        border: "1px solid var(--accent)",
        borderRadius: 8,
        padding: "0.95rem",
        background: "var(--bg)",
        display: "grid",
        gap: 14,
      }
    : {
        borderColor: "var(--accent)",
        display: "grid",
        gap: 14,
      };

  return (
    <div id="post-install-setup-panel" className={compact ? undefined : "card"} style={wrapperStyle}>
      <div className="row-between" style={{ gap: 8, flexWrap: "wrap", alignItems: "flex-start" }}>
        <div style={{ flex: "1 1 360px" }}>
          <h2
            style={{
              margin: 0,
              fontSize: "1rem",
              display: "flex",
              alignItems: "center",
              justifyContent: "flex-start",
              gap: 6,
            }}
          >
            <Sparkles size={15} color="var(--accent)" />
            Guided Quick Setup{packNames ? ` — ${packNames}` : ""}
          </h2>
          <p className="muted" style={{ margin: "3px 0 0", fontSize: "0.78rem" }}>
            Optional one-step setup to connect credentials, import starter recipes, and download
            companion configs. Secrets are saved to <code>.env</code> and never written in plaintext
            to <code>config.yaml</code>.
          </p>
        </div>
        {onClose && (
          <button className="sm" onClick={onClose} title="Close Quick Setup">
            <X size={13} /> Close
          </button>
        )}
      </div>

      {context.setup_fields.length > 0 && (
        <div style={{ display: "grid", gap: 8 }}>
          <div style={{ fontWeight: 600, fontSize: "0.84rem", display: "flex", alignItems: "center", gap: 6 }}>
            <KeyRound size={13} color="var(--accent)" />
            1. Credentials &amp; Connections
          </div>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))",
              gap: 10,
            }}
          >
            {context.setup_fields.map((fld) => (
              <label key={`${fld.plugin_id}:${fld.key}`} className="field" style={{ margin: 0 }}>
                <span style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <span>{fld.label}</span>
                  <span className="tag" style={{ fontSize: "0.68rem" }}>
                    {fld.plugin_id}
                  </span>
                  {fld.already_configured && (
                    <span className="badge b-ok" style={{ fontSize: "0.66rem" }}>
                      Configured
                    </span>
                  )}
                </span>
                <input
                  id={`quick-setup-field-${fld.key}`}
                  type={fld.secret ? "password" : "text"}
                  value={answers[fld.key] || ""}
                  onChange={(e) =>
                    setAnswers((prev) => ({ ...prev, [fld.key]: e.target.value }))
                  }
                  placeholder={
                    fld.already_configured
                      ? "Leave blank to keep existing value"
                      : fld.placeholder || ""
                  }
                  autoComplete="off"
                />
                {fld.help_text && (
                  <span className="muted" style={{ fontSize: "0.72rem" }}>
                    {fld.help_text}
                  </span>
                )}
              </label>
            ))}
          </div>
        </div>
      )}

      {context.recipes.length > 0 && (
        <div style={{ display: "grid", gap: 8 }}>
          <div style={{ fontWeight: 600, fontSize: "0.84rem", display: "flex", alignItems: "center", gap: 6 }}>
            <BookOpen size={13} color="var(--accent)" />
            {context.setup_fields.length > 0 ? "2." : "1."} Starter Recipes (Templates &amp; Routes)
          </div>
          <div style={{ display: "grid", gap: 6 }}>
            {context.recipes.map((rec) => {
              const key = `${rec.pack_id}:${rec.recipe_id}`;
              const checked = Boolean(selectedRecipes[key]);
              return (
                <label
                  key={key}
                  style={{
                    display: "grid",
                    gap: 4,
                    padding: "0.55rem 0.7rem",
                    borderRadius: 6,
                    border: `1px solid ${checked ? "var(--accent)" : "var(--border)"}`,
                    cursor: "pointer",
                  }}
                >
                  <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                    <span className="row" style={{ gap: 7 }}>
                      <input
                        id={`quick-setup-recipe-${rec.recipe_id}`}
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleRecipe(rec.pack_id, rec.recipe_id)}
                      />
                      <b style={{ fontSize: "0.82rem" }}>{rec.name}</b>
                      {rec.already_imported && (
                        <span className="badge b-ok" style={{ fontSize: "0.66rem" }}>
                          Already imported
                        </span>
                      )}
                    </span>
                    <span className="row" style={{ gap: 4, flexWrap: "wrap" }}>
                      {rec.templates.map((t) => (
                        <span key={`t:${t}`} className="tag" style={{ fontSize: "0.68rem" }}>
                          template: {t}
                        </span>
                      ))}
                      {rec.routes.map((r) => (
                        <span key={`r:${r}`} className="tag" style={{ fontSize: "0.68rem" }}>
                          route: {r}
                        </span>
                      ))}
                      {rec.targets.map((t) => (
                        <span key={`tg:${t}`} className="tag" style={{ fontSize: "0.68rem" }}>
                          target: {t}
                        </span>
                      ))}
                    </span>
                  </div>
                  {rec.description && (
                    <div className="muted" style={{ fontSize: "0.75rem", paddingLeft: 22 }}>
                      {rec.description}
                    </div>
                  )}
                </label>
              );
            })}
          </div>

          {anySelectedRecipeNeedsDest &&
            (context.existing_destinations.length > 0 || willCreateDiscordDest) && (
              <div className="row" style={{ gap: 8, flexWrap: "wrap", fontSize: "0.78rem" }}>
                <Sliders size={13} className="muted" />
                <span>Bind starter route destination:</span>
                <select
                  id="quick-setup-destination-select"
                  value={destinationId}
                  onChange={(e) => setDestinationId(e.target.value)}
                  style={{ fontSize: "0.78rem", padding: "0.25rem 0.45rem", maxWidth: 260 }}
                >
                  <option value="">
                    {willCreateDiscordDest
                      ? "Auto (discord_main — will be created)"
                      : "Auto (first configured destination)"}
                  </option>
                  {context.existing_destinations.map((d) => (
                    <option key={d} value={d}>
                      {d}
                    </option>
                  ))}
                </select>
              </div>
            )}
        </div>
      )}

      {(context.setup_fields.length > 0 || context.recipes.length > 0) && (
        <div className="row-between" style={{ gap: 10, flexWrap: "wrap" }}>
          <span className="muted" style={{ fontSize: "0.75rem" }}>
            {hasAnythingToApply
              ? `Ready to save ${Object.keys(nonEmptyAnswers).length} setting(s) and import ${chosenRecipes.length} recipe(s).`
              : "Fill in any optional field or select a starter recipe to apply."}
          </span>
          <button
            id="quick-setup-apply-btn"
            className="primary sm"
            disabled={applying || !hasAnythingToApply}
            onClick={applySetup}
          >
            <CheckCircle size={13} />{" "}
            {applying ? "Applying Quick Setup..." : "Save & Apply Quick Setup"}
          </button>
        </div>
      )}

      {applyResult && (
        <div
          id="quick-setup-summary"
          style={{
            border: "1px solid var(--ok, #3fb950)",
            borderRadius: 6,
            padding: "0.65rem 0.8rem",
            fontSize: "0.8rem",
            display: "grid",
            gap: 6,
          }}
        >
          <div style={{ fontWeight: 600, display: "flex", alignItems: "center", gap: 6 }}>
            <CheckCircle size={14} style={{ color: "var(--ok, #3fb950)" }} />
            Quick Setup Applied
          </div>
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            {applyResult.env_keys_updated.map((k) => (
              <span key={`env:${k}`} className="tag">
                .env: {k}
              </span>
            ))}
            {applyResult.destinations_updated.map((d) => (
              <span key={`dest:${d}`} className="tag">
                destination: {d}
              </span>
            ))}
            {applyResult.targets_updated.map((t) => (
              <span key={`tgt:${t}`} className="tag">
                target: {t}
              </span>
            ))}
            {applyResult.recipes_applied.map((r) => (
              <span key={`rec:${r.pack_id}:${r.recipe_id}`} className="badge b-ok">
                imported: {r.recipe_id}
              </span>
            ))}
            {applyResult.recipes_skipped.map((r) => (
              <span key={`skip:${r.pack_id}:${r.recipe_id}`} className="tag">
                skipped (exists): {r.recipe_id}
              </span>
            ))}
          </div>
          {context.post_setup_hints.length > 0 && (
            <ul className="muted" style={{ margin: "2px 0 0 1.1rem", padding: 0, fontSize: "0.76rem" }}>
              {context.post_setup_hints.map((hint, idx) => (
                <li key={idx}>{hint}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      {context.companions.length > 0 && (
        <div
          style={{
            display: "grid",
            gap: 8,
            paddingTop: "0.6rem",
            borderTop: "1px solid var(--border)",
          }}
        >
          <div style={{ fontWeight: 600, fontSize: "0.84rem", display: "flex", alignItems: "center", gap: 6 }}>
            <Download size={13} color="var(--accent)" />
            {(context.setup_fields.length > 0 ? 1 : 0) + (context.recipes.length > 0 ? 1 : 0) + 1}.
            Client Companion Downloads
          </div>
          {context.companions.map((comp) => (
            <div
              key={`${comp.pack_id}:${comp.companion_id}`}
              style={{
                border: "1px solid var(--border)",
                borderRadius: 6,
                padding: "0.65rem 0.75rem",
                display: "grid",
                gap: 6,
              }}
            >
              <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                <div>
                  <b style={{ fontSize: "0.83rem" }}>{comp.name}</b>{" "}
                  {comp.ingest_ready ? (
                    <span className="badge b-ok" style={{ fontSize: "0.68rem" }}>
                      Ingest Token Ready
                    </span>
                  ) : (
                    <span className="badge b-warn" style={{ fontSize: "0.68rem" }}>
                      Configure target above to embed token
                    </span>
                  )}
                  {comp.description && (
                    <div className="muted" style={{ fontSize: "0.75rem", marginTop: 2 }}>
                      {comp.description}
                    </div>
                  )}
                </div>
                <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                  <button
                    className="sm"
                    onClick={() => downloadCompanion(comp)}
                  >
                    <Download size={12} /> {comp.filename || "Download Archive"}
                  </button>
                  <button
                    id={`quick-setup-companion-cfg-${comp.companion_id}`}
                    className="primary sm"
                    onClick={() => generateCompanionConfig(comp)}
                  >
                    <FileCode size={12} /> Personal Config
                  </button>
                </div>
              </div>
              {comp.install_steps && comp.install_steps.length > 0 && (
                <ol
                  className="muted"
                  style={{ fontSize: "0.74rem", margin: "0 0 0 1.2rem", padding: 0 }}
                >
                  {comp.install_steps.map((step, i) => (
                    <li key={i}>{step}</li>
                  ))}
                </ol>
              )}
            </div>
          ))}

          {configPreview && (
            <div
              style={{
                border: "1px solid var(--accent)",
                borderRadius: 6,
                padding: "0.65rem 0.75rem",
                display: "grid",
                gap: 6,
              }}
            >
              <div className="row-between" style={{ gap: 8, flexWrap: "wrap" }}>
                <span style={{ fontSize: "0.82rem", fontWeight: 600 }}>
                  {configPreview.title} — <code>{configPreview.filename}</code>
                </span>
                <div className="row" style={{ gap: 6 }}>
                  <button
                    className="sm"
                    onClick={() => {
                      navigator.clipboard?.writeText(configPreview.content);
                      notify("Copied personal config to clipboard");
                    }}
                  >
                    <Copy size={12} /> Copy
                  </button>
                  <button
                    className="primary sm"
                    onClick={() => downloadTextFile(configPreview.filename, configPreview.content)}
                  >
                    <Download size={12} /> Save File
                  </button>
                  <button className="sm" onClick={() => setConfigPreview(null)}>
                    Hide
                  </button>
                </div>
              </div>
              {!configPreview.hasToken && (
                <div className="warn-box" style={{ fontSize: "0.75rem" }}>
                  No ingest token configured yet — fill in your settings above and click Save &amp;
                  Apply, then re-open Personal Config to populate <code>ingest_token</code>{" "}
                  automatically.
                </div>
              )}
              <pre
                style={{
                  margin: 0,
                  padding: "0.6rem",
                  borderRadius: 6,
                  overflowX: "auto",
                  fontSize: "0.74rem",
                  border: "1px solid var(--border)",
                }}
              >
                {configPreview.content}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
