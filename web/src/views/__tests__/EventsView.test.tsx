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

  it("deduplicates by (source_id, target_id, event_id), rejects raw frames on 403 downgrade, and restores loading on authorized reconnect", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const makeEv = (who: string, id = "100", ts = "2026-12-24T00:00:00Z") => ({
      event_id: id,
      event_type: "demo.ping",
      source_id: who,
      target_id: who,
      timestamp: ts,
      data: { origin: who },
    });

    let allowed = true;
    let polledList = [makeEv("src-a", "100", "2026-12-24T00:00:00Z")];
    let sampleCalls = 0;
    const controllers: ReadableStreamDefaultController<Uint8Array>[] = [];

    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            controllers.push(ctrl);
            enqueue(ctrl, "connected", {
              role: allowed ? "operator" : "member",
              can_view_events: allowed,
            });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        sampleCalls += 1;
        if (!allowed) return jsonResponse({ error: "Forbidden" }, 403);
        return jsonResponse({ samples: { "demo.ping": polledList } });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.doc",
                sample: { event_type: "demo.doc", data: { documented: true } },
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const flush = async (ms = 50) => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    };

    const clickRefresh = async () => {
      const btn = Array.from(container.querySelectorAll("button")).find((b) =>
        b.textContent?.includes("Refresh"),
      );
      expect(btn).toBeTruthy();
      await act(async () => {
        btn!.click();
        await vi.advanceTimersByTimeAsync(50);
      });
    };

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
    });
    await flush();

    // 1) Same event_id from a different source/target must NOT be dropped on Refresh
    polledList = [makeEv("src-b", "100", "2026-12-24T00:00:01Z")];
    await clickRefresh();
    expect(container.textContent).toContain("src-a");
    expect(container.textContent).toContain("src-b");

    // 2) Same event_id from a third source/target via live SSE must also be kept
    await act(async () => {
      enqueue(controllers[controllers.length - 1], "event", {
        event_type: "demo.ping",
        event: makeEv("src-c", "100", "2026-12-24T00:00:02Z"),
      });
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("src-c");

    // 3) Session downgrade -> Refresh gets 403: clears live payloads, reauths stream, rejects raw frames
    const streamCountBeforeDowngrade = controllers.length;
    allowed = false;
    await clickRefresh();
    expect(container.textContent).toContain("Restricted");
    expect(container.querySelector(".badge.b-ok")).toBeNull();
    expect(controllers.length).toBeGreaterThan(streamCountBeforeDowngrade);
    expect(container.textContent).not.toContain("src-a");
    expect(container.textContent).not.toContain("src-b");
    expect(container.textContent).toContain("demo.doc");

    // Raw frame injected into stream while restricted must be ignored
    await act(async () => {
      enqueue(controllers[controllers.length - 1], "event", {
        event_type: "demo.leaked",
        event: makeEv("src-leaked", "999", "2026-12-24T00:00:05Z"),
      });
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("demo.leaked");
    expect(container.textContent).not.toContain("src-leaked");

    // 4) Authorized reconnect restores Live badge, clears restriction, and resumes sample loading
    allowed = true;
    polledList = [makeEv("src-restored", "300", "2026-12-24T00:00:10Z")];
    const callsBeforeReconnect = sampleCalls;
    await act(async () => {
      controllers[controllers.length - 1].close();
      await vi.advanceTimersByTimeAsync(2200);
    });
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(sampleCalls).toBeGreaterThan(callsBeforeReconnect);
    expect(container.textContent).toContain("src-restored");

    const callsBeforeManualRefresh = sampleCalls;
    await clickRefresh();
    expect(sampleCalls).toBeGreaterThan(callsBeforeManualRefresh);
  });

  it("bounds stream reauthentication on conflicting 403/stream auth and blocks batched live selections when restricted", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    let streamCalls = 0;
    let samplesStatus = 200;
    let resolveSchemas: ((r: Response) => void) | null = null;
    const controllers: ReadableStreamDefaultController<Uint8Array>[] = [];

    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        streamCalls += 1;
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            controllers.push(ctrl);
            // Stream always advertises can_view_events: true (conflicting with 403 /samples)
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        if (samplesStatus === 403) return jsonResponse({ error: "Forbidden" }, 403);
        return jsonResponse({
          samples: {
            "demo.raw": [
              {
                event_id: "raw-1",
                event_type: "demo.raw",
                source_id: "secret-src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { secret: "RAW_PAYLOAD_VALUE" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return new Promise<Response>((resolve) => {
          resolveSchemas = resolve;
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });

    // Resolve /schemas (which queues Live: demo.raw) and immediately send restricted connected
    // in the same batched tick -> RawDataExplorer must NOT show RAW_PAYLOAD_VALUE.
    await act(async () => {
      resolveSchemas!(
        jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.doc",
                sample: { event_type: "demo.doc", data: { safe: "DOC_SAMPLE" } },
              },
            ],
          },
        }),
      );
      await Promise.resolve();
      enqueue(controllers[controllers.length - 1], "connected", {
        role: "member",
        can_view_events: false,
      });
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Restricted");
    expect(container.textContent).not.toContain("RAW_PAYLOAD_VALUE");
    expect(container.textContent).toContain("DOC_SAMPLE");

    // Re-authorize stream, then make /samples permanently 403 while /stream claims allowed:
    // clicking Refresh must trigger at most ONE reauth stream attempt, never an infinite loop.
    await act(async () => {
      enqueue(controllers[controllers.length - 1], "connected", {
        role: "operator",
        can_view_events: true,
      });
      await vi.advanceTimersByTimeAsync(50);
    });

    samplesStatus = 403;
    const streamsBeforeRefresh = streamCalls;
    const refreshBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshBtn!.click();
      await vi.advanceTimersByTimeAsync(500);
    });

    expect(streamCalls - streamsBeforeRefresh).toBe(1);
    expect(container.textContent).toContain("Restricted");
    expect(container.textContent).not.toContain("RAW_PAYLOAD_VALUE");

    // Once backend access recovers, an explicit Refresh must retry /api/v1/samples
    // and restore Live mode + raw samples even after auto-reauth was exhausted.
    samplesStatus = 200;
    await act(async () => {
      refreshBtn!.click();
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("Live Captured Events (1)");
    const rawItem = Array.from(container.querySelectorAll("button.nav-btn")).find((el) =>
      el.textContent?.includes("demo.raw"),
    ) as HTMLButtonElement | undefined;
    expect(rawItem).toBeDefined();
    await act(async () => {
      rawItem!.click();
    });
    expect(container.textContent).toContain("RAW_PAYLOAD_VALUE");
  });
});
