import React, { useEffect, useRef, useState } from "react";
import { api, type StudioTabSpec } from "../api";
import { useVocabulary } from "../vocabulary";

interface Props {
  tab: StudioTabSpec;
  notify: (msg: string, isErr?: boolean) => void;
}

const SANDBOX_CSP_META =
  `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">`;

function injectSandboxCsp(html: string): string {
  if (/<head[\s>]/i.test(html)) {
    return html.replace(/<head([^>]*)>/i, `<head$1>${SANDBOX_CSP_META}`);
  }
  return `${SANDBOX_CSP_META}${html}`;
}

const ALLOWED_GET_PATHS = new Set([
  "/api/v1/targets",
  "/api/v1/sources/overview",
  "/api/v1/entities",
  "/api/v1/campaigns",
  "/api/v1/health",
]);

const TARGET_POLL_RE = /^\/api\/v1\/targets\/[^/]+\/poll$/;
const PLUGIN_ACTION_RE = /^\/api\/v1\/plugins\/([^/]+)\/actions\/[^/]+$/;

/**
 * Canonicalize and validate a sandboxed plugin tab's API request against a strict
 * capability allowlist scoped to ``tabPluginId``. Returns the normalized path or null.
 */
export function resolveAllowedTabApiPath(
  rawPath: string,
  method: string,
  tabPluginId: string,
): string | null {
  if (!rawPath || typeof rawPath !== "string") return null;
  if (!rawPath.startsWith("/api/v1/") || rawPath.startsWith("//") || rawPath.includes("\\")) {
    return null;
  }
  // Reject encoded path traversal / slash smuggling before WHATWG URL normalization
  const lower = rawPath.toLowerCase();
  if (lower.includes("%2e") || lower.includes("%2f") || lower.includes("%5c")) {
    return null;
  }
  let parsed: URL;
  try {
    const base = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    parsed = new URL(rawPath, base);
    if (parsed.origin !== base) return null;
  } catch {
    return null;
  }
  const canonical = parsed.pathname;
  const upper = method.toUpperCase();
  if (upper === "GET") {
    if (!ALLOWED_GET_PATHS.has(canonical)) return null;
    return `${canonical}${parsed.search}`;
  }
  if (upper === "POST") {
    if (TARGET_POLL_RE.test(canonical)) {
      return `${canonical}${parsed.search}`;
    }
    const actionMatch = PLUGIN_ACTION_RE.exec(canonical);
    if (actionMatch && tabPluginId && decodeURIComponent(actionMatch[1]) === tabPluginId) {
      return `${canonical}${parsed.search}`;
    }
    return null;
  }
  return null;
}

function isSafeEntryUrl(url: string): boolean {
  if (!url) return false;
  if (url.includes("..") || url.startsWith("//") || url.includes("\\")) return false;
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
        if (!cancelled) setSrcDoc(injectSandboxCsp(html));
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
        const safePath = resolveAllowedTabApiPath(path, method, tab.plugin_id || "");
        if (!safePath) {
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
          const data = await api(safePath, opts);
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
  }, [tab.tab_id, tab.plugin_id, validUrl, branding, vocab, notify]);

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

  const usesBearer =
    typeof localStorage !== "undefined" && Boolean(localStorage.getItem("edbridge_api_token"));

  return (
    <div style={{ width: "100%" }}>
      {(!usesBearer || srcDoc !== null) && (
        <iframe
          ref={iframeRef}
          title={tab.label}
          sandbox="allow-scripts"
          src={usesBearer ? undefined : entryUrl}
          srcDoc={usesBearer ? srcDoc ?? undefined : undefined}
          style={{
            width: "100%",
            minHeight: height,
            height,
            border: "none",
            background: "transparent",
            borderRadius: 8,
          }}
        />
      )}
    </div>
  );
};
