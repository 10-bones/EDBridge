import React from "react";
import { api } from "../api";

interface Props {
  schema?: any;
  value: Record<string, any>;
  onChange: (next: Record<string, any>) => void;
}

export const SchemaForm: React.FC<Props> = ({ schema, value, onChange }) => {
  const props = schema?.properties || {};
  const required: string[] = schema?.required || [];
  const entries = Object.entries(props) as [string, any][];

  if (!entries.length) {
    return <p className="muted" style={{ fontSize: "0.8rem" }}>No extra settings required.</p>;
  }

  const update = (key: string, val: any) => onChange({ ...value, [key]: val });

  const genToken = async (key: string) => {
    try {
      const res = await api<{ token: string }>("/api/v1/tokens/generate", { method: "POST" });
      update(key, res.token);
    } catch {
      // handled silently
    }
  };

  return (
    <div>
      {schema?.description && <div className="warn-box">{schema.description}</div>}
      {entries.map(([key, def]) => {
        const label = `${def.title || key}${required.includes(key) ? " *" : ""}`;
        const cur = value[key] ?? def.default ?? "";
        const isSecret = def.format === "password" || /token|key|secret|webhook/i.test(key);

        if (def.type === "boolean") {
          return (
            <label className="check" key={key}>
              <input
                type="checkbox"
                checked={Boolean(value[key] ?? def.default ?? false)}
                onChange={(e) => update(key, e.target.checked)}
              />
              <span>{label}</span>
            </label>
          );
        }

        if (def.type === "number" || def.type === "integer") {
          return (
            <label className="field" key={key}>
              <span>{label}</span>
              <input
                type="number"
                value={cur}
                onChange={(e) => {
                  const raw = e.target.value;
                  if (raw === "") {
                    const next = { ...value };
                    delete next[key];
                    onChange(next);
                    return;
                  }
                  const parsed = def.type === "integer" ? parseInt(raw, 10) : parseFloat(raw);
                  if (Number.isFinite(parsed)) {
                    update(key, parsed);
                  }
                }}
              />
            </label>
          );
        }

        if (def.type === "array") {
          const text = Array.isArray(cur) ? cur.join(", ") : String(cur);
          return (
            <label className="field" key={key}>
              <span>{label} (comma-separated)</span>
              <input
                type="text"
                value={text}
                onChange={(e) =>
                  update(
                    key,
                    e.target.value
                      .split(",")
                      .map((s) => s.trim())
                      .filter(Boolean)
                  )
                }
              />
            </label>
          );
        }

        return (
          <label className="field" key={key}>
            <span>{label}</span>
            <div className="row" style={{ flexWrap: "nowrap" }}>
              <input
                type={isSecret ? "password" : "text"}
                value={String(cur)}
                placeholder={isSecret ? "Enter value or ${ENV_VAR}" : def.default || ""}
                onChange={(e) => update(key, e.target.value)}
              />
              {key === "ingest_token" && (
                <button type="button" className="sm" onClick={() => genToken(key)} style={{ whiteSpace: "nowrap" }}>
                  Generate
                </button>
              )}
            </div>
          </label>
        );
      })}
    </div>
  );
};
