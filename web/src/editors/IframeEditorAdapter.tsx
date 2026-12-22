import React, { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import type { EditorAdapterProps, EditorFormatAction, EditorHandle } from "./types";

/**
 * Sandboxed third-party editor plugin adapter communicating over JSON-RPC 2.0 postMessage.
 *
 * Security model:
 * - Uses ``sandbox="allow-scripts"`` WITHOUT ``allow-same-origin``, giving the plugin
 *   an opaque ``null`` origin so it cannot access cookies, localStorage, parent DOM,
 *   or authenticated ``/api/v1/*`` endpoints.
 * - Validates ``event.source === iframe.contentWindow`` and a per-instance random token.
 *
 * Protocol (JSON-RPC 2.0):
 * - Host -> Plugin:
 *   - ``edbridge.editor.init``          { token, value, singleLine, placeholder, formatSpec, theme }
 *   - ``edbridge.editor.setValue``      { token, value }
 *   - ``edbridge.editor.insertSnippet`` { token, snippet }
 *   - ``edbridge.editor.applyFormat``   { token, action }
 *   - ``edbridge.editor.focus``         { token }
 * - Plugin -> Host:
 *   - ``edbridge.editor.ready``         { token, height? }
 *   - ``edbridge.editor.change``        { token, value }
 *   - ``edbridge.editor.focus``         { token }
 *   - ``edbridge.editor.resize``        { token, height }
 */
const EDITOR_SANDBOX_CSP_META =
  `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">`;

function injectEditorSandboxCsp(html: string): string {
  if (/<head[\s>]/i.test(html)) {
    return html.replace(/<head([^>]*)>/i, `<head$1>${EDITOR_SANDBOX_CSP_META}`);
  }
  return `${EDITOR_SANDBOX_CSP_META}${html}`;
}

export const IframeEditorAdapter = forwardRef<EditorHandle, EditorAdapterProps>(
  function IframeEditorAdapter(
    {
      value,
      onChange,
      onFocus,
      placeholder = "",
      singleLine = false,
      minHeight = 135,
      style,
      formatSpec,
      pluginMeta,
    },
    ref,
  ) {
    const iframeRef = useRef<HTMLIFrameElement | null>(null);
    const readyRef = useRef<boolean>(false);
    const initSentRef = useRef<boolean>(false);
    const lastSentRef = useRef<string>(value);
    const onChangeRef = useRef(onChange);
    onChangeRef.current = onChange;
    const onFocusRef = useRef(onFocus);
    onFocusRef.current = onFocus;

    const [frameHeight, setFrameHeight] = useState<number>(singleLine ? 40 : Math.max(135, minHeight));
    const [loaded, setLoaded] = useState<boolean>(false);
    const [bearerSrcDoc, setBearerSrcDoc] = useState<string | null>(null);
    const [loadError, setLoadError] = useState<string>("");

    const token = useMemo(() => {
      if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
        return `ed_${crypto.randomUUID()}`;
      }
      return `ed_${Math.random().toString(36).slice(2)}_${Date.now().toString(36)}`;
    }, []);

    const entryUrl = pluginMeta?.entry_url || "";
    const isSafeEntryUrl = entryUrl.startsWith("/api/v1/plugins/") && !entryUrl.includes("..");

    // Support Bearer-token authenticated sessions by fetching the editor HTML with Authorization header
    useEffect(() => {
      readyRef.current = false;
      initSentRef.current = false;
      setLoaded(false);
      setLoadError("");
      setBearerSrcDoc(null);
      if (!isSafeEntryUrl) return;
      const bearer = typeof localStorage !== "undefined" ? localStorage.getItem("edbridge_api_token") || "" : "";
      if (!bearer) return;
      let cancelled = false;
      fetch(entryUrl, { headers: { Authorization: `Bearer ${bearer}` } })
        .then(async (res) => {
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          return res.text();
        })
        .then((html) => {
          if (!cancelled) setBearerSrcDoc(injectEditorSandboxCsp(html));
        })
        .catch((err) => {
          if (!cancelled) setLoadError(String(err?.message || err));
        });
      return () => {
        cancelled = true;
      };
    }, [entryUrl, isSafeEntryUrl]);

    const postRpc = (method: string, params: Record<string, unknown> = {}) => {
      const win = iframeRef.current?.contentWindow;
      if (!win) return;
      win.postMessage(
        {
          jsonrpc: "2.0",
          method,
          params: { token, ...params },
        },
        "*",
      );
    };

    useEffect(() => {
      const handler = (event: MessageEvent) => {
        if (!iframeRef.current || event.source !== iframeRef.current.contentWindow) return;
        // Sandboxed iframe without allow-same-origin always reports opaque origin "null"
        if (event.origin !== "null") return;
        const data = event.data;
        if (!data || typeof data !== "object" || data.jsonrpc !== "2.0") return;
        const params = data.params || {};
        // Accept initial ready before token handshake or matching token thereafter
        if (data.method !== "edbridge.editor.ready" && params.token !== token) return;

        if (data.method === "edbridge.editor.ready") {
          readyRef.current = true;
          initSentRef.current = true;
          setLoaded(true);
          if (typeof params.height === "number") {
            setFrameHeight(Math.max(36, Math.min(600, Math.round(params.height))));
          }
          postRpc("edbridge.editor.init", {
            value: lastSentRef.current,
            singleLine,
            placeholder,
            formatSpec: formatSpec || null,
            theme: "dark",
          });
        } else if (data.method === "edbridge.editor.change" && typeof params.value === "string") {
          const next = singleLine ? params.value.replace(/\r?\n/g, " ") : params.value;
          lastSentRef.current = next;
          onChangeRef.current(next);
        } else if (data.method === "edbridge.editor.focus") {
          onFocusRef.current?.();
        } else if (data.method === "edbridge.editor.resize" && typeof params.height === "number") {
          setFrameHeight(Math.max(36, Math.min(600, Math.round(params.height))));
        }
      };
      window.addEventListener("message", handler);
      return () => window.removeEventListener("message", handler);
    }, [token, singleLine, placeholder, formatSpec]);

    useEffect(() => {
      if (value === lastSentRef.current) return;
      lastSentRef.current = value;
      if (readyRef.current) {
        postRpc("edbridge.editor.setValue", { value });
      }
    }, [value]);

    useImperativeHandle(ref, () => ({
      focus: () => {
        iframeRef.current?.focus();
        postRpc("edbridge.editor.focus");
      },
      insertSnippet: (snippet: string) => {
        postRpc("edbridge.editor.insertSnippet", {
          snippet: singleLine ? snippet.replace(/\r?\n/g, " ") : snippet,
        });
      },
      applyFormat: (action: EditorFormatAction) => {
        postRpc("edbridge.editor.applyFormat", { action });
      },
    }));

    if (!isSafeEntryUrl) {
      return (
        <div className="rich-merge-editor muted" style={{ padding: "0.5rem", ...style }}>
          Editor plugin <code>{pluginMeta?.editor_id || "unknown"}</code> did not provide a valid asset URL.
        </div>
      );
    }

    if (loadError) {
      return (
        <div className="rich-merge-editor muted" style={{ padding: "0.5rem", color: "var(--err)", ...style }}>
          Failed to load editor plugin <code>{pluginMeta?.editor_id || "unknown"}</code>: {loadError}
        </div>
      );
    }

    const usesBearer = typeof localStorage !== "undefined" && Boolean(localStorage.getItem("edbridge_api_token"));

    return (
      <div
        className="iframe-editor-shell"
        onPointerDownCapture={() => onFocusRef.current?.()}
        style={{
          border: "1px solid var(--border)",
          borderRadius: 6,
          overflow: "hidden",
          background: "var(--bg-input, var(--bg))",
          ...style,
        }}
      >
        {!loaded && (
          <div className="muted" style={{ fontSize: "0.75rem", padding: "0.35rem 0.55rem" }}>
            Loading sandboxed editor plugin ({pluginMeta?.label || pluginMeta?.editor_id})...
          </div>
        )}
        {(!usesBearer || bearerSrcDoc !== null) && (
          <iframe
            ref={iframeRef}
            title={pluginMeta?.label || "Plugin Editor"}
            src={usesBearer ? undefined : entryUrl}
            srcDoc={usesBearer ? bearerSrcDoc || undefined : undefined}
            sandbox="allow-scripts"
            onLoad={() => {
              if (!readyRef.current && !initSentRef.current) {
                initSentRef.current = true;
                postRpc("edbridge.editor.init", {
                  value: lastSentRef.current,
                  singleLine,
                  placeholder,
                  formatSpec: formatSpec || null,
                  theme: "dark",
                });
              }
            }}
            style={{
              width: "100%",
              height: frameHeight,
              border: "none",
              display: "block",
              background: "transparent",
            }}
          />
        )}
      </div>
    );
  },
);
