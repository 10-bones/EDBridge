// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DashboardView } from "../DashboardView";
import type { AuthUser } from "../../api";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

const ADMIN_USER: AuthUser = {
  user_id: "u-admin",
  username: "admin",
  role: "admin",
};

describe("DashboardView SSE live updates & polling fallback", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
    vi.restoreAllMocks();
  });

  it("shows Live badge when /api/v1/stream emits connected and falls back to Polling when unavailable", async () => {
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: connected\ndata: {"role":"admin","can_view_events":true}\n\n',
          ),
        );
      },
    });

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return {
          ok: true,
          status: 200,
          body: stream,
        } as unknown as Response;
      }
      if (url === "/api/v1/status") {
        return jsonResponse({
          name: "TestBridge",
          version: "3.1.0",
          uptime_seconds: 12,
          plugins: 3,
          targets: 1,
          routes: 2,
          timers: 1,
        });
      }
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url === "/api/v1/history?limit=25") return jsonResponse({ history: [] });
      if (url === "/api/v1/deliveries?limit=25") return jsonResponse({ deliveries: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(container.textContent).toContain("TestBridge");
    expect(container.textContent).toContain("Live");
  });

  it("falls back cleanly to Polling when /api/v1/stream returns non-streaming response", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: false, status: 503, body: null } as unknown as Response;
      }
      if (url === "/api/v1/status") {
        return jsonResponse({
          name: "FallbackBridge",
          version: "3.1.0",
          uptime_seconds: 5,
          plugins: 1,
          targets: 0,
          routes: 0,
          timers: 0,
        });
      }
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url === "/api/v1/history?limit=25") return jsonResponse({ history: [] });
      if (url === "/api/v1/deliveries?limit=25") return jsonResponse({ deliveries: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(container.textContent).toContain("FallbackBridge");
    expect(container.textContent).toContain("Polling");
  });
});
