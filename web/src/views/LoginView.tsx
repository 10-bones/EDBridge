import React, { useState } from "react";
import { api } from "../api";

interface Props {
  onLogin: () => void;
}

export const LoginView: React.FC<Props> = ({ onLogin }) => {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");
    setBusy(true);
    try {
      await api("/api/v1/auth/login", { method: "POST", body: JSON.stringify({ username, password }) });
      onLogin();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="center-wrap">
      <form className="card center-card" onSubmit={submit} style={{ maxWidth: 380 }}>
        <h2 style={{ color: "var(--accent)" }}>ED-Bridge Sign In</h2>
        {error && <div className="warn-box" style={{ color: "var(--err)", borderColor: "var(--err)" }}>{error}</div>}
        <label className="field">
          <span>Username</span>
          <input type="text" required value={username} onChange={(e) => setUsername(e.target.value)} autoFocus />
        </label>
        <label className="field">
          <span>Password</span>
          <input type="password" required value={password} onChange={(e) => setPassword(e.target.value)} />
        </label>
        <button className="primary" type="submit" disabled={busy}>{busy ? "Signing in..." : "Sign In"}</button>
      </form>
    </div>
  );
};
