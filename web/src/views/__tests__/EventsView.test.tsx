// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EventsView } from "../EventsView";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

describe("EventsView SSE streaming, prototype safety, merge, and polling fallback", () => {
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
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("handles Object.prototype colliding event types and preserves live SSE events during initial load", async () => {
    const encoder = new TextEncoder();
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        streamController = controller;
        controller.enqueue(
          encoder.encode(
            'event: connected\ndata: {"role":"admin","can_view_events":true}\n\n',
          ),
        );
      },
    });

    let resolveSchemas!: (r: Response) => void;
    const schemasPromise = new Promise<Response>((resolve) => {
      resolveSchemas = resolve;
    });

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({
          samples: {
            "demo.initial": [
              { event_id: "ev-init", event_type: "demo.initial", timestamp: "2026-12-24T00:00:00Z" },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return schemasPromise;
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<EventsView notify={notify} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 15));
    });

    // Stream an event with prototype-colliding name 'constructor' while /schemas is still pending
    await act(async () => {
      streamController!.enqueue(
        encoder.encode(
          'event: event\ndata: {"event_type":"constructor","event":{"event_id":"ev-live","event_type":"constructor","timestamp":"2026-12-24T00:01:00Z"}}\n\n',
        ),
      );
      await new Promise((r) => setTimeout(r, 15));
    });

    // Complete /schemas now — must NOT discard 'ev-live'
    await act(async () => {
      resolveSchemas(jsonResponse({ type_catalog: { types: [] } }));
      await new Promise((r) => setTimeout(r, 15));
    });

    expect(container.textContent).toContain("Live");
    expect(container.textContent).toContain("demo.initial");
    expect(container.textContent).toContain("constructor");
  });

  it("shows Restricted badge when connected without can_view_events", async () => {
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: connected\ndata: {"role":"member","can_view_events":false}\n\n',
          ),
        );
      },
    });

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
      if (url === "/api/v1/schemas") return jsonResponse({ type_catalog: { types: [] } });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(container.textContent).toContain("Restricted");
    expect(container.querySelector(".badge.b-ok")).toBeNull();
  });

  it("polls /api/v1/samples while SSE is in polling fallback mode", async () => {
    vi.useFakeTimers();
    let sampleCalls = 0;

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: false, status: 404, body: null } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        sampleCalls += 1;
        return jsonResponse({
          samples: {
            "demo.polled": [
              {
                event_id: `ev-${sampleCalls}`,
                event_type: "demo.polled",
                timestamp: "2026-12-24T00:00:00Z",
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") return jsonResponse({ type_catalog: { types: [] } });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(container.textContent).toContain("Polling");
    expect(sampleCalls).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5200);
    });
    expect(sampleCalls).toBeGreaterThanOrEqual(2);
    expect(container.textContent).toContain("demo.polled");
  });
});
