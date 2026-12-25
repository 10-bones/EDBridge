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

  it("shows Restricted badge and still loads schemas when member gets 403 from /api/v1/samples", async () => {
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
      if (url === "/api/v1/samples") {
        return jsonResponse({ error: "Insufficient role" }, 403);
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.documented",
                sample: { event_type: "demo.documented", data: { hello: "world" } },
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 25));
    });

    expect(container.textContent).toContain("Restricted");
    expect(container.querySelector(".badge.b-ok")).toBeNull();
    expect(container.textContent).toContain("demo.documented");
  });

  it("retains newest polled events chronologically when bucket exceeds 50 samples", async () => {
    vi.useFakeTimers();
    let sampleCalls = 0;

    const makeBatch = (start: number, count: number) =>
      Array.from({ length: count }, (_, idx) => {
        const n = start + idx;
        const ts = new Date(Date.UTC(2026, 11, 24, 0, 0, n)).toISOString();
        return { event_id: `ev-${n}`, event_type: "demo.burst", timestamp: ts };
      });

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: false, status: 404, body: null } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        sampleCalls += 1;
        return jsonResponse({
          samples: {
            "demo.burst": sampleCalls === 1 ? makeBatch(0, 50) : makeBatch(50, 5),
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

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5200);
    });
    expect(sampleCalls).toBeGreaterThanOrEqual(2);
    // Newest event timestamp (00:00:54) must be retained at the top of the rendered list
    expect(container.textContent).toContain("2026-12-24 00:00:54");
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
