import React, { useEffect, useState } from "react";
import {
  Bot,
  Check,
  ChevronDown,
  ChevronRight,
  Send,
  Settings,
  ShieldCheck,
  Wrench,
  X,
} from "lucide-react";
import { api, AiChatResponse, AiProposal, AiStatus, AuthUser } from "../api";
import { useVocabulary } from "../vocabulary";

interface Props {
  notify: (msg: string, isErr?: boolean) => void;
  user: AuthUser | null;
  onOpenAiConfig?: () => void;
}

interface ChatEntry {
  role: "user" | "assistant";
  content: string;
  tool_trace?: AiChatResponse["tool_trace"];
  proposals?: AiProposal[];
  matched_skills?: string[];
  model?: string;
  provider?: string;
}

const STARTER_PROMPTS = [
  "Give me a health summary of this bridge, loaded packs, and any failing routes.",
  "Inspect the delivery outbox and tell me if anything is stuck in dead-letter.",
  "Summarize my active routes and schedules in plain English.",
  "Help me draft a new notification template and explain how to wire it to a route.",
];

export const AssistantView: React.FC<Props> = ({ notify, user, onOpenAiConfig }) => {
  const { branding } = useVocabulary();
  const [status, setStatus] = useState<AiStatus | null>(null);
  const [proposals, setProposals] = useState<AiProposal[]>([]);
  const [messages, setMessages] = useState<ChatEntry[]>([]);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [expandedTraces, setExpandedTraces] = useState<Record<number, boolean>>({});
  const [actingProposalId, setActingProposalId] = useState<string | null>(null);

  const canManageProposals = user?.role === "admin" || user?.role === "operator";

  const load = async () => {
    try {
      const st = await api<AiStatus>("/api/v1/ai/status");
      setStatus(st);
      if (canManageProposals) {
        const pr = await api<{ proposals: AiProposal[] }>("/api/v1/ai/proposals");
        setProposals(pr.proposals || []);
      }
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const sendPrompt = async (textOverride?: string) => {
    const prompt = (textOverride ?? input).trim();
    if (!prompt || sending) return;
    setInput("");
    const historyPayload = messages.map((m) => ({ role: m.role, content: m.content }));
    setMessages((prev) => [...prev, { role: "user", content: prompt }]);
    setSending(true);
    try {
      const res = await api<AiChatResponse>("/api/v1/ai/chat", {
        method: "POST",
        body: JSON.stringify({ prompt, history: historyPayload }),
      });
      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          content: res.reply,
          tool_trace: res.tool_trace || [],
          proposals: res.proposals || [],
          matched_skills: res.matched_skills || [],
          model: res.model,
          provider: res.provider,
        },
      ]);
      if (canManageProposals) {
        const pr = await api<{ proposals: AiProposal[] }>("/api/v1/ai/proposals");
        setProposals(pr.proposals || []);
      }
    } catch (err: any) {
      notify(err.message, true);
      setMessages((prev) => [
        ...prev,
        { role: "assistant", content: `Error: ${err.message}` },
      ]);
    } finally {
      setSending(false);
    }
  };

  const handleApprove = async (proposalId: string) => {
    setActingProposalId(proposalId);
    try {
      const res = await api<{ ok: boolean; proposal: AiProposal }>(
        `/api/v1/ai/proposals/${encodeURIComponent(proposalId)}/approve`,
        { method: "POST" },
      );
      if (res.ok) {
        notify(`Executed proposed action '${res.proposal.tool_name}'`);
      } else {
        notify(res.proposal.error || "Action failed during execution", true);
      }
      await load();
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setActingProposalId(null);
    }
  };

  const handleReject = async (proposalId: string) => {
    setActingProposalId(proposalId);
    try {
      await api(`/api/v1/ai/proposals/${encodeURIComponent(proposalId)}/reject`, {
        method: "POST",
      });
      notify("Proposal rejected");
      await load();
    } catch (err: any) {
      notify(err.message, true);
    } finally {
      setActingProposalId(null);
    }
  };

  const pendingProposals = proposals.filter((p) => p.status === "pending");

  return (
    <div>
      <div className="page-header">
        <div>
          <h1>AI Assistant &amp; Orchestrator</h1>
          <p>
            Optional local or account-based AI model connected to {branding.app_title || "Bridge Studio"} tools
            and Bridge Pack context.
          </p>
        </div>
        <div className="row" style={{ gap: "0.45rem" }}>
          {status && (
            <span className={`badge ${status.active ? "b-ok" : "b-info"}`}>
              <Bot size={12} />{" "}
              {status.active ? `${status.provider} · ${status.model} (${status.mode})` : "Model Not Attached"}
            </span>
          )}
          {user?.role === "admin" && onOpenAiConfig && (
            <button type="button" className="sm" onClick={onOpenAiConfig}>
              <Settings size={13} /> Configure Model
            </button>
          )}
        </div>
      </div>

      {status && !status.active ? (
        <div className="card" style={{ maxWidth: 720 }}>
          <div className="row" style={{ gap: "0.5rem", marginBottom: "0.5rem" }}>
            <Bot size={20} style={{ color: "var(--accent)" }} />
            <h2 style={{ margin: 0 }}>Attach a Local or Account-Based AI Model</h2>
          </div>
          <p className="muted" style={{ fontSize: "0.86rem", lineHeight: 1.5 }}>
            No AI model is currently enabled. You can optionally attach a <b>local model</b> (Ollama, LM Studio,
            vLLM, llama.cpp) for completely private on-host orchestration, or an <b>account-based model</b> (Google
            Gemini, OpenAI, Anthropic, OpenRouter) to:
          </p>
          <ul className="muted" style={{ fontSize: "0.84rem", lineHeight: 1.6, marginTop: "0.4rem" }}>
            <li>Inspect live health, loaded Bridge Packs, route history, and failed outbox deliveries.</li>
            <li>Draft report templates, schedules, and configuration snippets tailored to your active packs.</li>
            <li>
              Orchestrate routes and retries with human-in-the-loop <b>Pending Proposal</b> approvals (or scoped
              autonomous execution).
            </li>
          </ul>
          {user?.role === "admin" && onOpenAiConfig ? (
            <button type="button" className="primary" onClick={onOpenAiConfig}>
              <Settings size={14} /> Open AI Model Settings
            </button>
          ) : (
            <div className="muted" style={{ fontSize: "0.8rem" }}>
              Ask an administrator to configure an AI model under Configuration → AI Model.
            </div>
          )}
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: pendingProposals.length > 0 ? "1fr 340px" : "1fr", gap: "0.9rem" }}>
          <div className="card" style={{ display: "flex", flexDirection: "column", minHeight: 540 }}>
            {messages.length === 0 ? (
              <div style={{ flex: 1, padding: "0.5rem 0" }}>
                <div className="muted" style={{ fontSize: "0.82rem", marginBottom: "0.6rem" }}>
                  Try asking your attached model:
                </div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: "0.45rem" }}>
                  {STARTER_PROMPTS.map((sp) => (
                    <button
                      key={sp}
                      type="button"
                      className="sm"
                      onClick={() => sendPrompt(sp)}
                      style={{ textAlign: "left" }}
                    >
                      {sp}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: "0.75rem", marginBottom: "0.8rem" }}>
                {messages.map((m, idx) => (
                  <div
                    key={idx}
                    style={{
                      alignSelf: m.role === "user" ? "flex-end" : "flex-start",
                      maxWidth: "88%",
                      background: m.role === "user" ? "rgba(240, 136, 62, 0.14)" : "var(--bg-2)",
                      border: "1px solid var(--border)",
                      borderRadius: 10,
                      padding: "0.65rem 0.8rem",
                    }}
                  >
                    <div className="row-between" style={{ gap: "0.5rem", marginBottom: 4, fontSize: "0.72rem" }}>
                      <b style={{ color: m.role === "user" ? "var(--accent)" : "var(--text)" }}>
                        {m.role === "user" ? user?.username || "You" : `AI (${m.model || status?.model})`}
                      </b>
                      {m.tool_trace && m.tool_trace.length > 0 && (
                        <button
                          type="button"
                          className="sm"
                          style={{ padding: "0.1rem 0.4rem", fontSize: "0.7rem" }}
                          onClick={() =>
                            setExpandedTraces((prev) => ({ ...prev, [idx]: !prev[idx] }))
                          }
                        >
                          {expandedTraces[idx] ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
                          <Wrench size={10} /> {m.tool_trace.length} tool call(s)
                        </button>
                      )}
                    </div>
                    {expandedTraces[idx] && m.tool_trace && m.tool_trace.length > 0 && (
                      <div
                        style={{
                          marginBottom: "0.5rem",
                          padding: "0.45rem 0.55rem",
                          background: "var(--bg)",
                          borderRadius: 6,
                          fontSize: "0.73rem",
                          fontFamily: "var(--mono)",
                        }}
                      >
                        {m.tool_trace.map((t, ti) => (
                          <div key={ti} style={{ marginBottom: 3 }}>
                            <span className="tag" style={{ fontSize: "0.66rem", marginRight: 5 }}>
                              {t.status}
                            </span>
                            <b>{t.tool}</b>({JSON.stringify(t.arguments)})
                          </div>
                        ))}
                      </div>
                    )}
                    <div style={{ whiteSpace: "pre-wrap", fontSize: "0.84rem", lineHeight: 1.5 }}>
                      {m.content}
                    </div>
                    {m.matched_skills && m.matched_skills.length > 0 && (
                      <div className="row" style={{ gap: "0.3rem", marginTop: 6, flexWrap: "wrap" }}>
                        <span className="muted" style={{ fontSize: "0.68rem" }}>Skills:</span>
                        {m.matched_skills.map((sid) => (
                          <span key={sid} className="tag" style={{ fontSize: "0.66rem" }}>
                            {sid}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
                {sending && (
                  <div className="muted" style={{ fontSize: "0.8rem" }}>
                    Model is inspecting tools and thinking...
                  </div>
                )}
              </div>
            )}

            <div className="row" style={{ gap: "0.45rem", marginTop: "auto" }}>
              <input
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    sendPrompt();
                  }
                }}
                placeholder="Ask a question, diagnose a route, or request an orchestration action..."
                disabled={sending}
              />
              <button
                type="button"
                className="primary"
                onClick={() => sendPrompt()}
                disabled={sending || !input.trim()}
              >
                <Send size={14} /> Send
              </button>
            </div>
          </div>

          {pendingProposals.length > 0 && (
            <div className="card" style={{ alignSelf: "start" }}>
              <div className="row" style={{ gap: "0.4rem", marginBottom: "0.6rem" }}>
                <ShieldCheck size={16} style={{ color: "var(--accent)" }} />
                <h3 style={{ margin: 0 }}>Pending Action Proposals ({pendingProposals.length})</h3>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: "0.6rem" }}>
                {pendingProposals.map((p) => (
                  <div
                    key={p.proposal_id}
                    style={{
                      padding: "0.6rem",
                      border: "1px solid var(--border)",
                      borderRadius: 8,
                      background: "var(--bg-2)",
                      fontSize: "0.79rem",
                    }}
                  >
                    <div className="row-between" style={{ marginBottom: 4 }}>
                      <b>{p.tool_name}</b>
                      <span className="tag" style={{ fontSize: "0.66rem" }}>{p.required_role}</span>
                    </div>
                    <div className="muted" style={{ fontSize: "0.75rem", marginBottom: 5 }}>
                      {p.reason}
                    </div>
                    <pre
                      style={{
                        margin: "0 0 0.5rem 0",
                        padding: "0.4rem",
                        background: "var(--bg)",
                        borderRadius: 5,
                        fontSize: "0.71rem",
                        overflowX: "auto",
                      }}
                    >
                      {JSON.stringify(p.arguments, null, 2)}
                    </pre>
                    <div className="row" style={{ gap: "0.4rem" }}>
                      <button
                        type="button"
                        className="primary sm"
                        disabled={actingProposalId === p.proposal_id}
                        onClick={() => handleApprove(p.proposal_id)}
                      >
                        <Check size={12} /> Approve &amp; Run
                      </button>
                      <button
                        type="button"
                        className="sm"
                        disabled={actingProposalId === p.proposal_id}
                        onClick={() => handleReject(p.proposal_id)}
                      >
                        <X size={12} /> Reject
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
};
