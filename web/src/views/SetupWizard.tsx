import React, { useState } from "react";
import { api } from "../api";

interface Props {
  onComplete: () => void;
}

export const SetupWizard: React.FC<Props> = ({ onComplete }) => {
  const [authMode, setAuthMode] = useState<"local" | "remote">("local");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [cmdrName, setCmdrName] = useState("");
  const [rcKey, setRcKey] = useState("");
  const [webhook, setWebhook] = useState("");
  const [ingestToken, setIngestToken] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      const res = await api<{ ok: boolean; ingest_token: string }>("/api/v1/auth/setup", {
        method: "POST",
        body: JSON.stringify({
          auth_mode: authMode,
          username: authMode === "remote" ? username : "",
          password: authMode === "remote" ? password : "",
          cmdr_name: cmdrName,
          rc_api_key: rcKey,
          discord_webhook: webhook,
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
          <p>Your ED-Bridge instance is configured. If you use the <b>EDMC companion plugin</b>, copy this ingest token into <b>File → Settings → EDBridge</b>:</p>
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
        <p className="muted" style={{ marginTop: 0 }}>First-run setup wizard. Secrets are saved to <code>.env</code> and never exposed back to the browser.</p>

        {error && <div className="warn-box" style={{ color: "var(--err)", borderColor: "var(--err)" }}>{error}</div>}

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
              <input type="text" required value={username} onChange={(e) => setUsername(e.target.value)} />
            </label>
            <label className="field">
              <span>Admin Password * (min 6 chars)</span>
              <input type="password" required minLength={6} value={password} onChange={(e) => setPassword(e.target.value)} />
            </label>
          </>
        )}

        <label className="field">
          <span>Commander Name (optional)</span>
          <input type="text" value={cmdrName} onChange={(e) => setCmdrName(e.target.value)} placeholder="e.g. Jameson" />
        </label>

        <label className="field">
          <span>Raven Colonial API Key / rcc-key (optional)</span>
          <input type="password" value={rcKey} onChange={(e) => setRcKey(e.target.value)} placeholder="From ravencolonial.com/user" />
        </label>

        <label className="field">
          <span>Discord Webhook URL (optional)</span>
          <input type="password" value={webhook} onChange={(e) => setWebhook(e.target.value)} placeholder="https://discord.com/api/webhooks/..." />
        </label>

        <button className="primary" type="submit" disabled={busy}>
          {busy ? "Saving..." : "Finish Setup"}
        </button>
      </form>
    </div>
  );
};
