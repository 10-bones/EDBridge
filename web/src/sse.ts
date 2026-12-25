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
  onConnectAttempt?: () => void;
  onConnected?: (payload: Record<string, any>) => void;
  onEvent?: (payload: StreamEventMessage) => void;
  onRefresh?: (payload: StreamRefreshMessage) => void;
  onStatusChange?: (status: StreamStatus) => void;
  onAuthError?: (status: number) => void;
  /** Abort and reconnect if no bytes/keepalives arrive within this many ms (default 45000). */
  idleTimeoutMs?: number;
}

const DEFAULT_IDLE_TIMEOUT_MS = 45000;

/**
 * Subscribe to the authenticated Studio SSE endpoint (``GET /api/v1/stream``).
 *
 * Uses ``fetch`` + ``ReadableStream`` rather than ``EventSource`` so both session cookies
 * and ``Authorization: Bearer`` headers are supported seamlessly. Falls back to ``"polling"``
 * status cleanly if streaming is unavailable or temporarily disconnected, and retries
 * transient HTTP 5xx/429/408 and network disconnects with jittered exponential backoff.
 */
export function subscribeStudioStream(handlers: StudioStreamHandlers): () => void {
  let stopped = false;
  let controller: AbortController | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let idleTimer: ReturnType<typeof setTimeout> | null = null;
  let backoffMs = 1500;
  const idleTimeoutMs = Math.max(1000, handlers.idleTimeoutMs ?? DEFAULT_IDLE_TIMEOUT_MS);

  const setStatus = (next: StreamStatus) => {
    if (!stopped) handlers.onStatusChange?.(next);
  };

  const clearIdleTimer = () => {
    if (idleTimer) {
      clearTimeout(idleTimer);
      idleTimer = null;
    }
  };

  const resetIdleTimer = (activeController: AbortController) => {
    clearIdleTimer();
    idleTimer = setTimeout(() => {
      idleTimer = null;
      if (!stopped) {
        activeController.abort();
      }
    }, idleTimeoutMs);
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
    clearIdleTimer();
    if (stopped) return;
    setStatus("polling");
    const baseDelay = backoffMs;
    backoffMs = Math.min(backoffMs * 2, 15000);
    // Apply +/-25% jitter to prevent synchronized reconnect storms
    const delay = Math.max(250, Math.round(baseDelay * (0.75 + Math.random() * 0.5)));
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
    const activeController = new AbortController();
    controller = activeController;
    const headers: Record<string, string> = { Accept: "text/event-stream" };
    try {
      const token = localStorage.getItem("edbridge_api_token");
      if (token) headers["Authorization"] = `Bearer ${token}`;
    } catch {
      // Ignore storage errors in restricted environments
    }

    try {
      handlers.onConnectAttempt?.();
      resetIdleTimer(activeController);
      const res = await fetch("/api/v1/stream", {
        method: "GET",
        headers,
        credentials: "same-origin",
        signal: activeController.signal,
      });

      if (res.status === 401 || res.status === 403) {
        clearIdleTimer();
        setStatus("polling");
        handlers.onAuthError?.(res.status);
        return;
      }
      if (res.status >= 500 || res.status === 429 || res.status === 408) {
        scheduleReconnect();
        return;
      }
      if (!res.ok || !res.body || typeof res.body.getReader !== "function") {
        clearIdleTimer();
        setStatus("polling");
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let currentEvent = "message";
      let dataLines: string[] = [];

      const processLine = (rawLine: string) => {
        const line = rawLine.replace(/\r$/, "");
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
      };

      while (!stopped) {
        resetIdleTimer(activeController);
        const { done, value } = await reader.read();
        if (done) break;
        resetIdleTimer(activeController);
        buffer += decoder.decode(value, { stream: true });
        let nlIdx = buffer.indexOf("\n");
        while (nlIdx !== -1) {
          processLine(buffer.slice(0, nlIdx));
          buffer = buffer.slice(nlIdx + 1);
          nlIdx = buffer.indexOf("\n");
        }
      }

      // Flush any remaining bytes/frame buffered before EOF
      if (!stopped) {
        buffer += decoder.decode();
        if (buffer.length > 0) {
          for (const remLine of buffer.split("\n")) {
            processLine(remLine);
          }
          buffer = "";
        }
        if (dataLines.length > 0) {
          dispatchFrame(currentEvent, dataLines);
          dataLines = [];
        }
        scheduleReconnect();
      }
    } catch {
      if (!stopped) {
        scheduleReconnect();
      }
    } finally {
      clearIdleTimer();
    }
  };

  setStatus("connecting");
  void connect();

  return () => {
    stopped = true;
    clearIdleTimer();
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
