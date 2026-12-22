import React, { useState } from "react";
import { api, StudioSetupField } from "../api";

interface Props {
  initialAuthMode?: "local" | "remote";
  setupFields?: StudioSetupField[];
  postSetupHints?: string[];
  onComplete: () => void;
}

export const SetupWizard: React.FC<Props> = ({
  initialAuthMode = "local",
  setupFields = [],
  postSetupHints = [],
  onComplete,
}) => {
  const [authMode, setAuthMode] = useState<"local" | "remote">(initialAuthMode);
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [setupToken, setSetupToken] = useState("");
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [ingestToken, setIngestToken] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const headers: Record<string, string> = {};
      if (setupToken.trim()) {
        headers["X-EDBridge-Setup-Token"] = setupToken.trim();
      }
      const res = await api<{ ok: boolean; ingest_token: string }>("/api/v1/auth/setup", {
        method: "POST",
        headers,
        body: JSON.stringify({
          auth_mode: authMode,
          username: authMode === "remote" ? username : "",
          password: authMode === "remote" ? password : "",
          ...answers,
        }),
      });
      setIngestToken(res.ingest_token);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  if (ingestToken) {
    return (
      <div className="center-wrap">
        <div className="card center-card">
          <h2 style={{ color: "var(--accent)" }}>Setup Complete</h2>
          <p>
            Your ED-Bridge instance is configured. Save this ingest token for remote event senders:
          </p>
          {postSetupHints.map((hint, idx) => (
            <p key={idx} className="muted" style={{ fontSize: "0.85rem" }}>
              {hint}
            </p>
          ))}
          <pre className="code-box" style={{ marginBottom: "1rem" }}>{ingestToken}</pre>
          <button className="primary" onClick={onComplete}>Open ED-Bridge Studio</button>
        </div>
      </div>
    );
  }

  return (
    <div className="center-wrap">
      <form className="card center-card" onSubmit={submit}>
        <h2 style={{ color: "var(--accent)" }}>Welcome to ED-Bridge</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          First-run setup wizard. Secrets are saved to <code>.env</code> and never exposed back to the browser.
        </p>

        {error && (
          <div className="warn-box" style={{ color: "var(--err)", borderColor: "var(--err)" }}>
            {error}
          </div>
        )}

        <label className="field">
          <span>Deployment Mode</span>
          <select value={authMode} onChange={(e) => setAuthMode(e.target.value as any)}>
            <option value="local">Local Solo (this PC — no login prompt)</option>
            <option value="remote">Remote Group Aggregator (requires Admin login)</option>
          </select>
        </label>

        {authMode === "remote" && (
          <>
            <label className="field">
              <span>Admin Username *</span>
              <input
                type="text"
                required
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </label>
            <label className="field">
              <span>Admin Password * (min 6 chars)</span>
              <input
                type="password"
                required
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </label>
            <label className="field">
              <span>Bootstrap Setup Token (Docker / Remote)</span>
              <input
                type="password"
                value={setupToken}
                onChange={(e) => setSetupToken(e.target.value)}
                placeholder="EDBRIDGE_SETUP_TOKEN (if configured on the server)"
              />
              <span className="muted" style={{ fontSize: "0.75rem" }}>
                Required when initializing a remote or Docker instance over a non-loopback connection without an API token.
              </span>
            </label>
          </>
        )}

        {setupFields.map((fld) => (
          <label key={fld.key} className="field">
            <span>{fld.label}</span>
            <input
              type={fld.secret ? "password" : "text"}
              value={answers[fld.key] || ""}
              onChange={(e) => setAnswers((prev) => ({ ...prev, [fld.key]: e.target.value }))}
              placeholder={fld.placeholder || ""}
            />
            {fld.help_text && (
              <span className="muted" style={{ fontSize: "0.75rem" }}>{fld.help_text}</span>
            )}
          </label>
        ))}

        <button className="primary" type="submit" disabled={busy}>
          {busy ? "Saving..." : "Finish Setup"}
        </button>
      </form>
    </div>
  );
};
