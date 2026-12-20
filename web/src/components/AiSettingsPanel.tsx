import React, { useEffect, useState } from "react";
import { BookOpen, Bot, CheckCircle, Cpu, Cloud, RefreshCw, Save, Shield, ShieldAlert, Wrench } from "lucide-react";
import { api, AiPreset, AiRejectedSkill, AiSkillSummary, AiSkillsResponse, AiStatus } from "../api";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  onSaved?: () => void;
}

const MODE_OPTIONS = [
  {
    value: "assistant",
    label: "Assistant (Read-Only)",
    desc: "Answers questions, diagnoses failures, and drafts configs using read-only inspection tools. Cannot mutate state.",
  },
  {
    value: "orchestrator_confirm",
    label: "Orchestrator — Confirm Actions (Recommended)",
    desc: "Runs read-only diagnostics automatically and queues mutating actions as Pending Proposals for one-click approval.",
  },
  {
    value: "orchestrator_auto",
    label: "Orchestrator — Autonomous Allowlist",
    desc: "Executes explicitly allowlisted orchestration actions immediately within the signed-in user's RBAC role.",
  },
  {
    value: "disabled",
    label: "Disabled",
    desc: "Model settings saved, but chat and orchestration are paused.",
  },
];

export const AiSettingsPanel: React.FC<Props> = ({ notify, onSaved }) => {
  const [status, setStatus] = useState<AiStatus | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [provider, setProvider] = useState<AiStatus["provider"]>("ollama");
  const [model, setModel] = useState("llama3.2");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [saveKeyToEnv, setSaveKeyToEnv] = useState(true);
  const [mode, setMode] = useState<AiStatus["mode"]>("orchestrator_confirm");
  const [allowedActions, setAllowedActions] = useState<string[]>([]);
  const [systemPrompt, setSystemPrompt] = useState("");
  const [temperature, setTemperature] = useState(0.2);
  const [maxTokens, setMaxTokens] = useState(1536);
  const [maxToolRounds, setMaxToolRounds] = useState(5);
  const [maxAutoSkills, setMaxAutoSkills] = useState(2);
  const [skillTrustMode, setSkillTrustMode] = useState<"verified" | "all_enabled">("verified");
  const [allowLocalEndpoint, setAllowLocalEndpoint] = useState(true);

  const [skills, setSkills] = useState<AiSkillSummary[]>([]);
  const [rejectedSkills, setRejectedSkills] = useState<AiRejectedSkill[]>([]);
  const [previewSkillId, setPreviewSkillId] = useState<string | null>(null);
  const [previewMarkdown, setPreviewMarkdown] = useState<string>("");

  const [fetchedModels, setFetchedModels] = useState<string[]>([]);
  const [checking, setChecking] = useState(false);
  const [fetchingModels, setFetchingModels] = useState(false);
  const [saving, setSaving] = useState(false);
  const [checkResult, setCheckResult] = useState<{ ok: boolean; detail: string } | null>(null);

  const load = async () => {
    try {
      const [st, skRes] = await Promise.all([
        api<AiStatus>("/api/v1/ai/status"),
        api<AiSkillsResponse>("/api/v1/ai/skills").catch(() => ({
          skill_trust_mode: "verified" as const,
          skills: [],
          rejected: [],
        })),
      ]);
      setStatus(st);
      setEnabled(st.enabled);
      setProvider(st.provider);
      setModel(st.model);
      setBaseUrl(st.configured_base_url || "");
      setApiKeyInput(st.has_api_key ? "••••••••" : "");
      setMode(st.mode);
      setAllowedActions(st.allowed_actions || []);
      setSystemPrompt(st.system_prompt || "");
      setTemperature(st.temperature ?? 0.2);
      setMaxTokens(st.max_tokens ?? 1536);
      setMaxToolRounds(st.max_tool_rounds ?? 5);
      setMaxAutoSkills(st.max_auto_skills ?? 2);
      setSkillTrustMode(st.skill_trust_mode || "verified");
      setAllowLocalEndpoint(st.allow_local_endpoint ?? true);
      setSkills(skRes.skills || []);
      setRejectedSkills(skRes.rejected || []);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const currentPreset: AiPreset | undefined = status?.presets?.find((p) => p.provider === provider);

  const selectPreset = (preset: AiPreset) => {
    setProvider(preset.provider);
    setModel(preset.default_model);
    setBaseUrl("");
    setFetchedModels([]);
    setCheckResult(null);
    if (preset.requires_api_key && !apiKeyInput && preset.api_key_env_hint) {
      setApiKeyInput(`\${${preset.api_key_env_hint}}`);
    } else if (!preset.requires_api_key && apiKeyInput.startsWith("${")) {
      setApiKeyInput("");
    }
  };

  const toggleAction = (act: string) => {
    setAllowedActions((prev) =>
      prev.includes(act) ? prev.filter((a) => a !== act) : [...prev, act],
    );
  };

  const toggleSkill = async (skillId: string, nextEnabled: boolean) => {
    try {
      await api(`/api/v1/ai/skills/${encodeURIComponent(skillId)}`, {
        method: "PUT",
        body: JSON.stringify({ enabled: nextEnabled }),
      });
      notify(`${nextEnabled ? "Enabled" : "Disabled"} skill '${skillId}'`);
      await load();
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const inspectSkill = async (skillId: string) => {
    if (previewSkillId === skillId) {
      setPreviewSkillId(null);
      setPreviewMarkdown("");
      return;
    }
    try {
      const res = await api<{ skill: AiSkillSummary }>(
        `/api/v1/ai/skills/${encodeURIComponent(skillId)}`,
      );
      setPreviewSkillId(skillId);
      setPreviewMarkdown(res.skill.instructions || "");
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  const buildPayload = () => {
    const payload: Record<string, any> = {
      enabled,
      provider,
      model: model.trim(),
      base_url: baseUrl.trim(),
      mode,
      allowed_actions: allowedActions,
      system_prompt: systemPrompt,
      temperature: Number(temperature),
      max_tokens: Number(maxTokens),
      max_tool_rounds: Number(maxToolRounds),
      max_auto_skills: Number(maxAutoSkills),
      skill_trust_mode: skillTrustMode,
      allow_local_endpoint: allowLocalEndpoint,
    };
    const rawKey = apiKeyInput.trim();
    if (rawKey && rawKey !== "••••••••") {
      if (saveKeyToEnv && !rawKey.startsWith("${") && currentPreset?.api_key_env_hint) {
        const envName = currentPreset.api_key_env_hint;
        payload.api_key = `\${${envName}}`;
        payload.env_updates = { [envName]: rawKey };
      } else {
        payload.api_key = rawKey;
      }
    } else if (rawKey === "") {
      payload.api_key = "";
    }
    return payload;
  };

  const buildProbePayload = () => {
    const p = buildPayload();
    const rawKey = apiKeyInput.trim();
    if (rawKey && rawKey !== "••••••••") {
      p.api_key = rawKey;
    }
    delete p.env_updates;
    return p;
  };

  const testConnection = async () => {
    setChecking(true);
    setCheckResult(null);
    try {
      const res = await api<any>("/api/v1/ai/check", {
        method: "POST",
        body: JSON.stringify(buildProbePayload()),
      });
      if (res.ok) {
        setCheckResult({
          ok: true,
          detail: `Connected to ${res.provider} (${res.base_url}) — ${res.models_found ?? 0} model(s) discovered.`,
        });
        if (Array.isArray(res.sample_models) && res.sample_models.length > 0) {
          setFetchedModels(res.sample_models);
        }
      } else {
        setCheckResult({ ok: false, detail: res.error || "Connection check failed" });
      }
    } catch (err: any) {
      setCheckResult({ ok: false, detail: err.message });
    } finally {
      setChecking(false);
    }
  };

  const fetchModels = async () => {
    setFetchingModels(true);
    try {
      const res = await api<{ ok: boolean; models: string[]; error?: string }>("/api/v1/ai/models", {
        method: "POST",
        body: JSON.stringify(buildProbePayload()),
      });
      const list = res.models || [];
      setFetchedModels(list);
      if (list.length > 0 && !list.includes(model)) {
        setModel(list[0]);
      }
      notify(`Discovered ${list.length} model(s) from ${provider}`);
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setFetchingModels(false);
    }
  };

  const save = async () => {
    setSaving(true);
    try {
      await api("/api/v1/ai/config", {
        method: "PUT",
        body: JSON.stringify(buildPayload()),
      });
      notify("Saved AI Assistant & Orchestrator settings");
      await load();
      if (onSaved) onSaved();
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setSaving(false);
    }
  };

  if (!status) {
    return <div className="muted">Loading AI orchestrator settings...</div>;
  }

  return (
    <div>
      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="row-between" style={{ marginBottom: "0.5rem" }}>
          <div className="row" style={{ gap: "0.5rem" }}>
            <Bot size={18} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Optional AI Assistant &amp; Orchestrator</h2>
            <span className={`badge ${enabled && mode !== "disabled" ? "b-ok" : "b-info"}`}>
              {enabled && mode !== "disabled" ? `Active (${mode})` : "Off"}
            </span>
          </div>
          <label className="row" style={{ gap: "0.45rem", cursor: "pointer", fontSize: "0.85rem" }}>
            <input
              type="checkbox"
              checked={enabled}
              onChange={(e) => setEnabled(e.target.checked)}
              style={{ width: "auto" }}
            />
            <b>Enable AI Model</b>
          </label>
        </div>
        <p className="muted" style={{ fontSize: "0.82rem", margin: 0 }}>
          Attach a <b>local model</b> (Ollama, LM Studio, vLLM, llama.cpp) or an <b>account-based cloud model</b>{" "}
          (Google Gemini, OpenAI, Anthropic, OpenRouter) to diagnose issues, answer questions, draft configs, and
          orchestrate routes with RBAC &amp; approval guardrails. Secrets are always masked before reaching the model.
        </p>
      </div>

      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <h3 style={{ marginTop: 0, marginBottom: "0.6rem" }}>1. Choose Model Provider (Local or Account-Based)</h3>
        <div className="grid-2" style={{ gap: "0.55rem", marginBottom: "0.85rem" }}>
          {(status.presets || []).map((preset) => {
            const active = provider === preset.provider;
            return (
              <button
                key={preset.provider}
                type="button"
                onClick={() => selectPreset(preset)}
                style={{
                  textAlign: "left",
                  padding: "0.65rem 0.75rem",
                  border: active ? "1px solid var(--accent)" : "1px solid var(--border)",
                  background: active ? "rgba(240, 136, 62, 0.1)" : "var(--bg-2)",
                  borderRadius: 8,
                  cursor: "pointer",
                  color: "var(--text)",
                }}
              >
                <div className="row-between" style={{ marginBottom: 3 }}>
                  <span className="row" style={{ gap: "0.4rem", fontWeight: 600, fontSize: "0.84rem" }}>
                    {preset.kind === "local" ? <Cpu size={14} /> : <Cloud size={14} />}
                    {preset.label}
                  </span>
                  <span className="tag" style={{ fontSize: "0.68rem" }}>
                    {preset.kind === "local" ? "Local" : preset.kind === "account" ? "Account" : "Local / Cloud"}
                  </span>
                </div>
                <div className="muted" style={{ fontSize: "0.74rem", lineHeight: 1.35 }}>
                  {preset.description}
                </div>
              </button>
            );
          })}
        </div>

        <div className="grid-2" style={{ gap: "0.75rem" }}>
          <div>
            <label>Model ID</label>
            <div className="row" style={{ gap: "0.4rem" }}>
              <input
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder={currentPreset?.default_model || "llama3.2"}
              />
              <button
                type="button"
                className="sm"
                onClick={fetchModels}
                disabled={fetchingModels}
                title="Query provider for available models"
              >
                <RefreshCw size={12} /> {fetchingModels ? "..." : "Fetch"}
              </button>
            </div>
            {fetchedModels.length > 0 && (
              <select
                style={{ marginTop: "0.35rem", fontSize: "0.78rem" }}
                value={fetchedModels.includes(model) ? model : ""}
                onChange={(e) => e.target.value && setModel(e.target.value)}
              >
                <option value="">Select discovered model ({fetchedModels.length})...</option>
                {fetchedModels.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            )}
          </div>

          <div>
            <label>Endpoint Base URL (optional override)</label>
            <input
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder={currentPreset?.default_base_url || "http://127.0.0.1:11434"}
            />
          </div>

          <div>
            <label>
              API Key {currentPreset?.requires_api_key ? "(Required for account provider)" : "(Optional for local)"}
            </label>
            <input
              type="password"
              value={apiKeyInput}
              onChange={(e) => setApiKeyInput(e.target.value)}
              placeholder={
                currentPreset?.api_key_env_hint
                  ? `\${${currentPreset.api_key_env_hint}} or paste key`
                  : "Leave blank for local Ollama"
              }
            />
            {currentPreset?.api_key_env_hint && (
              <label className="row muted" style={{ gap: "0.35rem", marginTop: 4, fontSize: "0.74rem" }}>
                <input
                  type="checkbox"
                  checked={saveKeyToEnv}
                  onChange={(e) => setSaveKeyToEnv(e.target.checked)}
                  style={{ width: "auto" }}
                />
                Store pasted secret in <code>.env</code> as <code>{currentPreset.api_key_env_hint}</code> (keeps{" "}
                <code>config.yaml</code> secret-free)
              </label>
            )}
          </div>

          <div>
            <label>Local Endpoint Access</label>
            <label className="row" style={{ gap: "0.45rem", marginTop: 6, fontSize: "0.82rem" }}>
              <input
                type="checkbox"
                checked={allowLocalEndpoint}
                onChange={(e) => setAllowLocalEndpoint(e.target.checked)}
                style={{ width: "auto" }}
              />
              Allow localhost / LAN endpoints for local providers (in local auth mode)
            </label>
          </div>
        </div>
      </div>

      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="row" style={{ gap: "0.45rem", marginBottom: "0.6rem" }}>
          <Shield size={16} style={{ color: "var(--accent)" }} />
          <h3 style={{ margin: 0 }}>2. Operating Role &amp; Orchestration Guardrails</h3>
        </div>

        <div className="grid-2" style={{ gap: "0.55rem", marginBottom: "0.85rem" }}>
          {MODE_OPTIONS.map((opt) => {
            const active = mode === opt.value;
            return (
              <button
                key={opt.value}
                type="button"
                onClick={() => setMode(opt.value as AiStatus["mode"])}
                style={{
                  textAlign: "left",
                  padding: "0.6rem 0.75rem",
                  border: active ? "1px solid var(--accent)" : "1px solid var(--border)",
                  background: active ? "rgba(240, 136, 62, 0.1)" : "var(--bg-2)",
                  borderRadius: 8,
                  cursor: "pointer",
                  color: "var(--text)",
                }}
              >
                <div style={{ fontWeight: 600, fontSize: "0.83rem", marginBottom: 3 }}>{opt.label}</div>
                <div className="muted" style={{ fontSize: "0.74rem", lineHeight: 1.35 }}>{opt.desc}</div>
              </button>
            );
          })}
        </div>

        <div style={{ marginBottom: "0.85rem" }}>
          <div className="row" style={{ gap: "0.4rem", marginBottom: "0.4rem" }}>
            <Wrench size={14} />
            <b style={{ fontSize: "0.83rem" }}>Allowed Orchestration Actions</b>
          </div>
          <div className="grid-2" style={{ gap: "0.4rem" }}>
            {Object.entries(status.action_catalog || {}).map(([actKey, meta]) => (
              <label
                key={actKey}
                className="row"
                style={{
                  gap: "0.5rem",
                  padding: "0.45rem 0.6rem",
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                  fontSize: "0.79rem",
                  cursor: "pointer",
                }}
              >
                <input
                  type="checkbox"
                  checked={allowedActions.includes(actKey)}
                  onChange={() => toggleAction(actKey)}
                  style={{ width: "auto" }}
                />
                <div>
                  <div>
                    <b>{meta.label}</b> <span className="tag" style={{ fontSize: "0.66rem" }}>{meta.required_role}</span>
                  </div>
                  <div className="muted" style={{ fontSize: "0.72rem" }}>{meta.description}</div>
                </div>
              </label>
            ))}
          </div>
        </div>

        <div className="grid-3" style={{ gap: "0.65rem", marginBottom: "0.75rem" }}>
          <div>
            <label>Temperature (0.0 - 2.0)</label>
            <input
              type="number"
              step="0.1"
              min="0"
              max="2"
              value={temperature}
              onChange={(e) => setTemperature(parseFloat(e.target.value) || 0)}
            />
          </div>
          <div>
            <label>Max Output Tokens</label>
            <input
              type="number"
              min="64"
              max="32768"
              value={maxTokens}
              onChange={(e) => setMaxTokens(parseInt(e.target.value, 10) || 1024)}
            />
          </div>
          <div>
            <label>Max Tool Rounds per Turn</label>
            <input
              type="number"
              min="0"
              max="12"
              value={maxToolRounds}
              onChange={(e) => setMaxToolRounds(parseInt(e.target.value, 10) || 0)}
            />
          </div>
        </div>

        <div>
          <label>Custom Administrator Instructions (optional)</label>
          <textarea
            rows={3}
            value={systemPrompt}
            onChange={(e) => setSystemPrompt(e.target.value)}
            placeholder="Optional extra guidance appended to the system prompt (loaded Bridge Packs and Skills Library also contribute context automatically)."
          />
        </div>
      </div>

      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="row-between" style={{ marginBottom: "0.55rem" }}>
          <div className="row" style={{ gap: "0.45rem" }}>
            <BookOpen size={16} style={{ color: "var(--accent)" }} />
            <h3 style={{ margin: 0 }}>3. Internal &amp; Authorized Plugin Skills Library</h3>
            <span className="tag">{skills.length} loaded</span>
          </div>
          <span className="muted" style={{ fontSize: "0.75rem" }}>
            Built-in Core skills + namespaced skills from authorized plugins &amp; Bridge Packs
          </span>
        </div>

        <div className="grid-2" style={{ gap: "0.75rem", marginBottom: "0.75rem" }}>
          <div>
            <label>Plugin / Pack Skill Authorization Policy</label>
            <select
              value={skillTrustMode}
              onChange={(e) => setSkillTrustMode(e.target.value as "verified" | "all_enabled")}
            >
              <option value="verified">
                Verified Only (Recommended — Built-in, installed wheels, or Ed25519/HMAC signed)
              </option>
              <option value="all_enabled">
                All Enabled Plugins &amp; Packs (Allow unsigned local directory skills; tampered still blocked)
              </option>
            </select>
          </div>
          <div>
            <label>Auto-Attached Matched Skills per Prompt (0 - 8)</label>
            <input
              type="number"
              min="0"
              max="8"
              value={maxAutoSkills}
              onChange={(e) => setMaxAutoSkills(parseInt(e.target.value, 10) || 0)}
            />
          </div>
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: "0.45rem" }}>
          {skills.map((sk) => (
            <div
              key={sk.skill_id}
              style={{
                padding: "0.55rem 0.7rem",
                border: "1px solid var(--border)",
                borderRadius: 8,
                background: "var(--bg-2)",
              }}
            >
              <div className="row-between" style={{ gap: "0.5rem" }}>
                <div className="row" style={{ gap: "0.4rem", flexWrap: "wrap" }}>
                  <b style={{ fontSize: "0.83rem" }}>{sk.name}</b>
                  <code style={{ fontSize: "0.73rem" }}>{sk.skill_id}</code>
                  <span className={`badge ${sk.source_kind === "builtin" ? "b-info" : "b-ok"}`}>
                    {sk.source_kind === "builtin"
                      ? "Internal Core"
                      : `${sk.source_kind}: ${sk.source_id}`}
                  </span>
                  <span className="tag" style={{ fontSize: "0.68rem" }}>
                    trust: {sk.trust_status}
                  </span>
                  <span className="tag" style={{ fontSize: "0.68rem" }}>
                    role: {sk.min_role}+
                  </span>
                </div>
                <div className="row" style={{ gap: "0.45rem" }}>
                  <button
                    type="button"
                    className="sm"
                    onClick={() => inspectSkill(sk.skill_id)}
                  >
                    {previewSkillId === sk.skill_id ? "Hide Playbook" : "View SKILL.md"}
                  </button>
                  <label className="row" style={{ gap: "0.3rem", fontSize: "0.76rem", cursor: "pointer" }}>
                    <input
                      type="checkbox"
                      checked={sk.enabled}
                      onChange={(e) => toggleSkill(sk.skill_id, e.target.checked)}
                      style={{ width: "auto" }}
                    />
                    {sk.enabled ? "Enabled" : "Off"}
                  </label>
                </div>
              </div>
              <div className="muted" style={{ fontSize: "0.76rem", marginTop: 3 }}>
                {sk.description}
              </div>
              {sk.tags && sk.tags.length > 0 && (
                <div className="row" style={{ gap: "0.3rem", marginTop: 4, flexWrap: "wrap" }}>
                  {sk.tags.slice(0, 8).map((tg) => (
                    <span key={tg} className="tag" style={{ fontSize: "0.65rem" }}>
                      #{tg}
                    </span>
                  ))}
                </div>
              )}
              {previewSkillId === sk.skill_id && (
                <pre
                  style={{
                    marginTop: "0.55rem",
                    marginBottom: 0,
                    padding: "0.6rem",
                    background: "var(--bg)",
                    borderRadius: 6,
                    fontSize: "0.73rem",
                    whiteSpace: "pre-wrap",
                    maxHeight: 260,
                    overflowY: "auto",
                  }}
                >
                  {previewMarkdown}
                </pre>
              )}
            </div>
          ))}
        </div>

        {rejectedSkills.length > 0 && (
          <div style={{ marginTop: "0.75rem" }}>
            <div className="row" style={{ gap: "0.4rem", marginBottom: "0.35rem", fontSize: "0.8rem" }}>
              <ShieldAlert size={14} style={{ color: "var(--warn)" }} />
              <b>Blocked / Unauthorized Skills ({rejectedSkills.length})</b>
            </div>
            {rejectedSkills.map((rej) => (
              <div
                key={`${rej.source_id}:${rej.skill_id}`}
                style={{
                  padding: "0.45rem 0.65rem",
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                  fontSize: "0.75rem",
                  marginBottom: 4,
                }}
              >
                <code>{rej.skill_id}</code> ({rej.source_kind}: {rej.source_id}) —{" "}
                <span className="muted">{rej.reason}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      {checkResult && (
        <div
          className="card"
          style={{
            marginBottom: "0.8rem",
            borderColor: checkResult.ok ? "var(--ok)" : "var(--err)",
            fontSize: "0.82rem",
          }}
        >
          <span className={`badge ${checkResult.ok ? "b-ok" : "b-err"}`} style={{ marginRight: 8 }}>
            {checkResult.ok ? "Connected" : "Error"}
          </span>
          {checkResult.detail}
        </div>
      )}

      <div className="row" style={{ gap: "0.55rem" }}>
        <button type="button" onClick={testConnection} disabled={checking}>
          <CheckCircle size={14} /> {checking ? "Testing..." : "Test Model Connection"}
        </button>
        <button type="button" className="primary" onClick={save} disabled={saving}>
          <Save size={14} /> {saving ? "Saving..." : "Save AI Settings"}
        </button>
      </div>
    </div>
  );
};
