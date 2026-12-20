import React, { useEffect, useRef, useState } from "react";
import { api, type StudioTabSpec } from "../api";
import { useVocabulary } from "../vocabulary";

interface Props {
  tab: StudioTabSpec;
  notify: (msg: string, isErr?: boolean) => void;
}

const BLOCKED_API_PREFIXES = [
  "/api/v1/auth/",
  "/api/v1/users",
  "/api/v1/security",
  "/api/v1/config",
  "/api/v1/ai",
];

function isAllowedTabApiPath(path: string): boolean {
  if (!path.startsWith("/api/v1/")) return false;
  if (path.includes("..") || path.startsWith("//")) return false;
  return !BLOCKED_API_PREFIXES.some((prefix) => path.startsWith(prefix));
}

function isSafeEntryUrl(url: string): boolean {
  if (!url) return false;
  if (url.includes("..") || url.startsWith("//")) return false;
  return url.startsWith("/api/v1/packs/") || url.startsWith("/api/v1/plugins/");
}

function makeSessionId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `tab_${crypto.randomUUID()}`;
  }
  return `tab_${Math.random().toString(36).slice(2, 12)}_${Date.now()}`;
}

export const SandboxedPluginTab: React.FC<Props> = ({ tab, notify }) => {
  const { branding, vocab } = useVocabulary();
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const sessionIdRef = useRef<string>(makeSessionId());
  const initSentRef = useRef(false);
  const [height, setHeight] = useState(680);
  const [srcDoc, setSrcDoc] = useState<string | null>(null);
  const [loadErr, setLoadErr] = useState<string>("");

  const entryUrl = tab.entry_url || "";
  const validUrl = isSafeEntryUrl(entryUrl);

  // Bearer-token fallback: fetch asset HTML via authenticated fetch when edbridge_api_token is set
  useEffect(() => {
    setLoadErr("");
    setSrcDoc(null);
    initSentRef.current = false;
    if (!validUrl) return;
    const token = localStorage.getItem("edbridge_api_token");
    if (!token) return;
    let cancelled = false;
    fetch(entryUrl, {
      headers: { Authorization: `Bearer ${token}` },
      credentials: "same-origin",
    })
      .then(async (res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.text();
      })
      .then((html) => {
        if (!cancelled) setSrcDoc(html);
      })
      .catch((err) => {
        if (!cancelled) setLoadErr(`Failed loading tab asset: ${err.message}`);
      });
    return () => {
      cancelled = true;
    };
  }, [entryUrl, validUrl]);

  useEffect(() => {
    if (!validUrl) return;
    const onMessage = async (event: MessageEvent) => {
      const iframeWin = iframeRef.current?.contentWindow;
      if (!iframeWin || event.source !== iframeWin) return;
      // Strict sandbox="allow-scripts" gives opaque "null" origin
      if (event.origin !== "null") return;
      const msg = event.data;
      if (!msg || typeof msg !== "object") return;

      if (msg.type === "edbridge.tab.ready") {
        if (initSentRef.current) return;
        initSentRef.current = true;
        iframeWin.postMessage(
          {
            type: "edbridge.tab.init",
            version: "1.0",
            sessionId: sessionIdRef.current,
            tabId: tab.tab_id,
            branding,
            vocabulary: vocab,
          },
          "*",
        );
        return;
      }

      if (msg.sessionId !== sessionIdRef.current) return;

      if (msg.type === "edbridge.tab.notify") {
        notify(String(msg.message || ""), Boolean(msg.isError));
        return;
      }

      if (msg.type === "edbridge.tab.resize") {
        const nextH = Number(msg.height);
        if (Number.isFinite(nextH) && nextH >= 240 && nextH <= 4000) {
          setHeight(Math.round(nextH));
        }
        return;
      }

      if (msg.type === "edbridge.tab.api") {
        const reqId = msg.requestId;
        const path = String(msg.path || "");
        const method = String(msg.method || "GET").toUpperCase();
        if (!isAllowedTabApiPath(path) || !["GET", "POST"].includes(method)) {
          iframeWin.postMessage(
            {
              type: "edbridge.tab.api.result",
              sessionId: sessionIdRef.current,
              requestId: reqId,
              ok: false,
              error: `API path or method not permitted for sandboxed tab: ${method} ${path}`,
            },
            "*",
          );
          return;
        }
        try {
          const opts: RequestInit = { method };
          if (method === "POST" && msg.body !== undefined) {
            opts.body = typeof msg.body === "string" ? msg.body : JSON.stringify(msg.body);
          }
          const data = await api(path, opts);
          iframeWin.postMessage(
            {
              type: "edbridge.tab.api.result",
              sessionId: sessionIdRef.current,
              requestId: reqId,
              ok: true,
              data,
            },
            "*",
          );
        } catch (err: any) {
          iframeWin.postMessage(
            {
              type: "edbridge.tab.api.result",
              sessionId: sessionIdRef.current,
              requestId: reqId,
              ok: false,
              error: err?.message || "API request failed",
            },
            "*",
          );
        }
      }
    };

    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [tab.tab_id, validUrl, branding, vocab, notify]);

  if (!validUrl) {
    return (
      <div className="card">
        <h2>{tab.label}</h2>
        <p className="muted">
          {tab.description || `Contributed by '${tab.plugin_id}'. No sandboxed entry asset configured.`}
        </p>
      </div>
    );
  }

  if (loadErr) {
    return <div className="warn-box">{loadErr}</div>;
  }

  return (
    <div style={{ width: "100%" }}>
      <iframe
        ref={iframeRef}
        title={tab.label}
        sandbox="allow-scripts"
        src={srcDoc === null ? entryUrl : undefined}
        srcDoc={srcDoc ?? undefined}
        style={{
          width: "100%",
          minHeight: height,
          height,
          border: "none",
          background: "transparent",
          borderRadius: 8,
        }}
      />
    </div>
  );
};
