export type StreamStatus = "connecting" | "live" | "polling";

export interface StreamEventMessage {
  event_id?: string;
  event_type: string;
  source_id?: string;
  target_id?: string | null;
  timestamp?: string;
  event?: Record<string, any>;
}

export interface StreamRefreshMessage {
  areas?: string[];
  reason?: string;
  timestamp?: string;
}

export interface StudioStreamHandlers {
  onConnected?: (payload: Record<string, any>) => void;
  onEvent?: (payload: StreamEventMessage) => void;
  onRefresh?: (payload: StreamRefreshMessage) => void;
  onStatusChange?: (status: StreamStatus) => void;
}

/**
 * Subscribe to the authenticated Studio SSE endpoint (``GET /api/v1/stream``).
 *
 * Uses ``fetch`` + ``ReadableStream`` rather than ``EventSource`` so both session cookies
 * and ``Authorization: Bearer`` headers are supported seamlessly. Falls back to ``"polling"``
 * status cleanly if streaming is unavailable or temporarily disconnected.
 */
export function subscribeStudioStream(handlers: StudioStreamHandlers): () => void {
  let stopped = false;
  let controller: AbortController | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let backoffMs = 1500;

  const setStatus = (next: StreamStatus) => {
    if (!stopped) handlers.onStatusChange?.(next);
  };

  const dispatchFrame = (eventName: string, dataLines: string[]) => {
    if (stopped || dataLines.length === 0) return;
    const raw = dataLines.join("\n").trim();
    if (!raw) return;
    let parsed: any;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return;
    }
    if (eventName === "connected") {
      setStatus("live");
      backoffMs = 1500;
      handlers.onConnected?.(parsed);
    } else if (eventName === "event") {
      handlers.onEvent?.(parsed as StreamEventMessage);
    } else if (eventName === "refresh") {
      handlers.onRefresh?.(parsed as StreamRefreshMessage);
    }
  };

  const scheduleReconnect = () => {
    if (stopped) return;
    setStatus("polling");
    const delay = backoffMs;
    backoffMs = Math.min(backoffMs * 2, 15000);
    retryTimer = setTimeout(() => {
      retryTimer = null;
      if (!stopped) void connect();
    }, delay);
  };

  const connect = async () => {
    if (stopped || typeof fetch !== "function") {
      setStatus("polling");
      return;
    }
    controller = new AbortController();
    const headers: Record<string, string> = { Accept: "text/event-stream" };
    try {
      const token = localStorage.getItem("edbridge_api_token");
      if (token) headers["Authorization"] = `Bearer ${token}`;
    } catch {
      // Ignore storage errors in restricted environments
    }

    try {
      const res = await fetch("/api/v1/stream", {
        method: "GET",
        headers,
        credentials: "same-origin",
        signal: controller.signal,
      });

      if (res.status === 401 || res.status === 403) {
        setStatus("polling");
        return;
      }
      if (!res.ok || !res.body || typeof res.body.getReader !== "function") {
        setStatus("polling");
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let currentEvent = "message";
      let dataLines: string[] = [];

      while (!stopped) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let nlIdx = buffer.indexOf("\n");
        while (nlIdx !== -1) {
          const line = buffer.slice(0, nlIdx).replace(/\r$/, "");
          buffer = buffer.slice(nlIdx + 1);
          if (line === "") {
            dispatchFrame(currentEvent, dataLines);
            currentEvent = "message";
            dataLines = [];
          } else if (line.startsWith(":")) {
            // SSE keepalive comment
          } else if (line.startsWith("event:")) {
            currentEvent = line.slice(6).trim() || "message";
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          }
          nlIdx = buffer.indexOf("\n");
        }
      }
      if (!stopped) {
        scheduleReconnect();
      }
    } catch {
      if (!stopped) {
        scheduleReconnect();
      }
    }
  };

  setStatus("connecting");
  void connect();

  return () => {
    stopped = true;
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (controller) {
      controller.abort();
      controller = null;
    }
  };
}
