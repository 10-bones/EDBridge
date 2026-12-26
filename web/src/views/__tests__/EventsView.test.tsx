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

  it("rechecks restriction sequence on delayed schemas, preserves polling on manual Refresh, and ignores stale Refresh 403s", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A: Delayed initial /schemas must NOT select pre-restriction raw samples after recovery
    let resolveInitialSchemas: ((res: Response) => void) | null = null;
    let schemasCall = 0;
    let samplesPayload: Record<string, any[]> = {
      "demo.raw": [
        {
          event_id: "pre-1",
          event_type: "demo.raw",
          source_id: "secret-src",
          timestamp: "2026-12-24T00:00:00Z",
          data: { secret: "PRE_RESTRICTION_SECRET" },
        },
      ],
    };
    const controllers: ReadableStreamDefaultController<Uint8Array>[] = [];

    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controllers.push(controller);
            enqueue(controller, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({ samples: samplesPayload });
      }
      if (url === "/api/v1/schemas") {
        schemasCall += 1;
        if (schemasCall === 1) {
          return new Promise<Response>((resolve) => {
            resolveInitialSchemas = resolve;
          });
        }
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });

    // Restrict via SSE (increments restrictionSeq), then recover via Refresh with empty samples
    await act(async () => {
      enqueue(controllers[controllers.length - 1], "connected", {
        role: "member",
        can_view_events: false,
      });
      await vi.advanceTimersByTimeAsync(50);
    });
    samplesPayload = {};
    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click();
      await vi.advanceTimersByTimeAsync(50);
    });

    // Now the original delayed /schemas resolves: must NOT resurrect PRE_RESTRICTION_SECRET
    await act(async () => {
      resolveInitialSchemas!(jsonResponse({ type_catalog: { types: [] } }));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("PRE_RESTRICTION_SECRET");

    // Unmount Part A cleanly before Part B/C
    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B & C: Network 503 SSE -> manual Refresh preserves polling; overlapping Refresh ignores stale 403
    let streamAttempts = 0;
    let sampleCallCount = 0;
    let sampleMode: "ok" | "403" | "defer403" | "recover" = "ok";
    let resolveDeferred403: ((res: Response) => void) | null = null;

    const fetchBC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamAttempts += 1;
        if (streamAttempts === 1) {
          return jsonResponse({ error: "Service Unavailable" }, 503);
        }
        // Stall subsequent reconnects to simulate slow network
        return new Promise<Response>(() => {});
      }
      if (url === "/api/v1/samples") {
        sampleCallCount += 1;
        if (sampleMode === "403") {
          return jsonResponse({ error: "Forbidden" }, 403);
        }
        if (sampleMode === "defer403") {
          return new Promise<Response>((resolve) => {
            resolveDeferred403 = resolve;
          });
        }
        if (sampleMode === "recover") {
          return jsonResponse({
            samples: {
              "demo.recovered": [
                {
                  event_id: "rec-1",
                  event_type: "demo.recovered",
                  source_id: "src",
                  timestamp: "2026-12-24T01:00:00Z",
                  data: { value: "RECOVERED_EVENT" },
                },
              ],
            },
          });
        }
        return jsonResponse({ samples: {} });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchBC);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Polling");
    const streamsBeforeManualRefresh = streamAttempts;

    // Manual Refresh during network polling fallback must NOT restart SSE or stop 5s polling
    const refreshBC = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshBC!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamAttempts).toBe(streamsBeforeManualRefresh);
    expect(container.textContent).toContain("Polling");
    const samplesBeforeInterval = sampleCallCount;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5200);
    });
    expect(sampleCallCount).toBeGreaterThan(samplesBeforeInterval);

    // Trigger 403 restriction, then overlap Refresh #1 (deferred 403) with Refresh #2 (200 recover)
    sampleMode = "403";
    await act(async () => {
      refreshBC!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("Live Captured Events (1)");

    sampleMode = "defer403";
    await act(async () => {
      refreshBC!.click();
      await Promise.resolve();
    });
    expect(resolveDeferred403).not.toBeNull();

    sampleMode = "recover";
    await act(async () => {
      refreshBC!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Live Captured Events (1)");
    expect(container.textContent).toContain("demo.recovered");

    // Stale Refresh #1 now completes with 403 -> MUST NOT wipe Refresh #2's recovered state
    await act(async () => {
      resolveDeferred403!(jsonResponse({ error: "Forbidden" }, 403));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Live Captured Events (1)");
    expect(container.textContent).toContain("demo.recovered");
  });

  it("honors 403 overlapped with 503, keeps >5s slow polls, and skips default selection on superseded StrictMode loads", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A: 403 overlapped with a newer 503 MUST still clear the selected live raw payload
    const deferredSamples: ((res: Response) => void)[] = [];
    let initialServed = false;
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        if (!initialServed) {
          initialServed = true;
          return jsonResponse({
            samples: {
              "demo.live": [
                {
                  event_id: "live-1",
                  event_type: "demo.live",
                  source_id: "src",
                  timestamp: "2026-12-24T00:00:00Z",
                  data: { secret: "SENSITIVE_LIVE_VALUE" },
                },
              ],
            },
          });
        }
        return new Promise<Response>((resolve) => {
          deferredSamples.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.doc",
                sample: { event_type: "demo.doc", data: { safe: "SAFE_DOC" } },
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("SENSITIVE_LIVE_VALUE");

    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click(); // req #2 (will return 403)
      refreshA!.click(); // req #3 (will return 503)
      await Promise.resolve();
    });
    expect(deferredSamples.length).toBe(2);

    // Resolve newer req #3 with 503 first, then older req #2 with 403 -> MUST clear live payload!
    await act(async () => {
      deferredSamples[1](jsonResponse({ error: "Service Unavailable" }, 503));
      await Promise.resolve();
      deferredSamples[0](jsonResponse({ error: "Forbidden" }, 403));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("SENSITIVE_LIVE_VALUE");
    expect(container.textContent).toContain("SAFE_DOC");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B: Slow >5s polling responses arriving in order MUST all populate the inspector
    let pollIdx = 0;
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return jsonResponse({ error: "Service Unavailable" }, 503);
      }
      if (url === "/api/v1/samples") {
        const idx = ++pollIdx;
        return new Promise<Response>((resolve) => {
          setTimeout(() => {
            resolve(
              jsonResponse({
                samples: {
                  [`demo.slow_${idx}`]: [
                    {
                      event_id: `slow-${idx}`,
                      event_type: `demo.slow_${idx}`,
                      source_id: "src",
                      timestamp: `2026-12-24T00:00:0${idx}Z`,
                      data: { seq: idx },
                    },
                  ],
                },
              }),
            );
          }, 6000);
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(18000);
    });
    expect(container.textContent).toContain("demo.slow_1");
    expect(container.textContent).toContain("demo.slow_2");
    expect(container.textContent).toContain("demo.slow_3");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part C: React.StrictMode double-mount where mount #2 settles /samples first and
    // mount #1 settles /schemas first -> mount #1 MUST NOT steal selection with doc sample.
    const strictSamplesResolvers: ((res: Response) => void)[] = [];
    const strictSchemasResolvers: ((res: Response) => void)[] = [];
    const fetchC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return new Promise<Response>((resolve) => {
          strictSamplesResolvers.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return new Promise<Response>((resolve) => {
          strictSchemasResolvers.push(resolve);
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchC);

    await act(async () => {
      root.render(
        <React.StrictMode>
          <EventsView notify={vi.fn()} />
        </React.StrictMode>,
      );
      await Promise.resolve();
    });
    expect(strictSamplesResolvers.length).toBe(2);

    const liveResp = () =>
      jsonResponse({
        samples: {
          "demo.strict": [
            {
              event_id: "strict-1",
              event_type: "demo.strict",
              source_id: "src",
              timestamp: "2026-12-24T00:00:00Z",
              data: { strictLive: "STRICT_LIVE_SELECTED" },
            },
          ],
        },
      });
    const docResp = () =>
      jsonResponse({
        type_catalog: {
          types: [
            {
              type_id: "demo.doc",
              sample: { event_type: "demo.doc", data: { safe: "DOC_FALLBACK_ONLY" } },
            },
          ],
        },
      });

    // Mount #2 finishes /samples first, then Mount #1 finishes /samples (superseded) and /schemas first
    await act(async () => {
      strictSamplesResolvers[1](liveResp());
      await Promise.resolve();
      strictSamplesResolvers[0](liveResp());
      await Promise.resolve();
    });
    expect(strictSchemasResolvers.length).toBe(2);

    await act(async () => {
      // Mount #1's /schemas resolves before Mount #2's /schemas
      strictSchemasResolvers[1](docResp());
      await Promise.resolve();
      strictSchemasResolvers[0](docResp());
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("STRICT_LIVE_SELECTED");
  });

  it("clears raw payloads on 401, lets newer 200 supersede older 401, restores batched polling, suppresses stale errors, and highlights deduplicated selection", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A: 401 clears previously accepted raw payloads; older 401 does NOT block newer in-flight 200;
    // superseded 503 does NOT emit a stale error toast.
    const notify = vi.fn();
    const pendingSamples: ((res: Response) => void)[] = [];
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return new Promise<Response>((resolve) => {
          pendingSamples.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={notify} />);
      await Promise.resolve();
    });
    expect(pendingSamples.length).toBe(1);

    // Let initial #1 succeed and confirm MUST_CLEAR_ON_401 is actively rendered before triggering 401
    await act(async () => {
      pendingSamples[0](
        jsonResponse({
          samples: {
            "demo.secret": [
              {
                event_id: "s-1",
                event_type: "demo.secret",
                source_id: "src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { secret: "MUST_CLEAR_ON_401" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("MUST_CLEAR_ON_401");

    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click();
      await Promise.resolve();
    });
    expect(pendingSamples.length).toBe(2);

    // Refresh #2 fails with 401 -> MUST clear both buckets and actively displayed selection!
    await act(async () => {
      pendingSamples[1](jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("MUST_CLEAR_ON_401");
    expect(container.textContent).toContain("Live Captured Events (0)");

    // Overlap two Refreshes (#3 -> 401, #4 -> 200): older #3 returning 401 MUST NOT suppress newer #4's 200,
    // and pre-401 MUST_CLEAR_ON_401 MUST stay absent after reauth!
    await act(async () => {
      refreshA!.click();
      refreshA!.click();
      await Promise.resolve();
    });
    expect(pendingSamples.length).toBe(4);
    await act(async () => {
      pendingSamples[2](jsonResponse({ error: "Unauthorized" }, 401));
      await Promise.resolve();
      pendingSamples[3](
        jsonResponse({
          samples: {
            "demo.reauth": [
              {
                event_id: "reauth-1",
                event_type: "demo.reauth",
                source_id: "src",
                timestamp: "2026-12-24T00:01:00Z",
                data: { ok: "REAUTH_RECOVERED" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("MUST_CLEAR_ON_401");
    expect(container.textContent).toContain("demo.reauth");
    expect(container.textContent).toContain("Live Captured Events (1)");

    // Overlap two Refreshes (older -> stale 503, newer -> 200 first): stale 503 MUST NOT call notify()
    notify.mockClear();
    const beforeStaleCheck = pendingSamples.length;
    await act(async () => {
      refreshA!.click();
      refreshA!.click();
      await Promise.resolve();
    });
    expect(pendingSamples.length).toBe(beforeStaleCheck + 2);
    await act(async () => {
      pendingSamples[beforeStaleCheck + 1](jsonResponse({ samples: {} }));
      await Promise.resolve();
      pendingSamples[beforeStaleCheck](jsonResponse({ error: "Transient 503" }, 503));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(notify).not.toHaveBeenCalled();

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B: Batched 403 -> 200 in polling fallback mode restores 5s polling AND highlights deduplicated selection
    let sampleCalls = 0;
    const batchResolvers: ((res: Response) => void)[] = [];
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return jsonResponse({ error: "Not Found" }, 404);
      }
      if (url === "/api/v1/samples") {
        sampleCalls += 1;
        if (sampleCalls <= 2) {
          return new Promise<Response>((resolve) => {
            batchResolvers.push(resolve);
          });
        }
        return jsonResponse({
          samples: {
            "demo.dup": [
              {
                event_id: "dup-1",
                event_type: "demo.dup",
                source_id: "src",
                timestamp: "2026-12-24T00:02:00Z",
                data: { ok: "DUP_LIVE" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await Promise.resolve();
    });
    const refreshB = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshB!.click();
      await Promise.resolve();
    });
    expect(batchResolvers.length).toBe(2);

    // Settle #1 (403) and #2 (200) inside the SAME act/batch -> 5s polling MUST still fire afterward!
    await act(async () => {
      batchResolvers[0](jsonResponse({ error: "Forbidden" }, 403));
      batchResolvers[1](
        jsonResponse({
          samples: {
            "demo.dup": [
              {
                event_id: "dup-1",
                event_type: "demo.dup",
                source_id: "src",
                timestamp: "2026-12-24T00:02:00Z",
                data: { ok: "DUP_LIVE" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    const callsAfterBatch = sampleCalls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10500);
    });
    expect(sampleCalls).toBeGreaterThanOrEqual(callsAfterBatch + 2);

    // Trigger another overlapping Refresh returning the same event_id -> live nav button stays highlighted active
    await act(async () => {
      refreshB!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    const dupBtn = Array.from(container.querySelectorAll("button.nav-btn")).find((b) =>
      b.textContent?.includes("demo.dup"),
    );
    expect(dupBtn?.className).toContain("active");
  });

  it("orders schema 401s and stale SSE 401s by dispatch sequence and scopes deduplicated row highlight by event type", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A: Schema 401 from load #1 invalidates earlier-issued pending /samples #2
    const samplesResolversA: ((res: Response) => void)[] = [];
    const schemasResolversA: ((res: Response) => void)[] = [];
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return jsonResponse({ error: "Not Found" }, 404);
      }
      if (url === "/api/v1/samples") {
        return new Promise<Response>((resolve) => {
          samplesResolversA.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return new Promise<Response>((resolve) => {
          schemasResolversA.push(resolve);
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await Promise.resolve();
    });
    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click(); // /samples #2 (older than /schemas #1 which hasn't dispatched yet!)
      await Promise.resolve();
    });
    expect(samplesResolversA.length).toBe(2);

    // Load #1 settles /samples 200 -> dispatches /schemas with a NEWER sequence -> /schemas returns 401
    await act(async () => {
      samplesResolversA[0](jsonResponse({ samples: {} }));
      await Promise.resolve();
    });
    expect(schemasResolversA.length).toBe(1);
    await act(async () => {
      schemasResolversA[0](jsonResponse({ error: "Unauthorized" }, 401));
      await Promise.resolve();
      // Earlier-issued /samples #2 now resolves 200 -> MUST be rejected by newer schema 401!
      samplesResolversA[1](
        jsonResponse({
          samples: {
            "demo.leaked": [
              {
                event_id: "leak-1",
                event_type: "demo.leaked",
                source_id: "src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { secret: "LEAKED_AFTER_SCHEMA_401" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("LEAKED_AFTER_SCHEMA_401");
    expect(container.textContent).toContain("Live Captured Events (0)");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B: Deferred /api/v1/stream 401 arriving AFTER a newer Refresh 200 MUST NOT clear recovered data
    let resolveDeferredStream: ((res: Response) => void) | null = null;
    let bSampleCalls = 0;
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return new Promise<Response>((resolve) => {
          resolveDeferredStream = resolve;
        });
      }
      if (url === "/api/v1/samples") {
        bSampleCalls += 1;
        return jsonResponse({
          samples: {
            "demo.fresh": [
              {
                event_id: "fresh-1",
                event_type: "demo.fresh",
                source_id: "src",
                timestamp: "2026-12-24T00:05:00Z",
                data: { ok: "REFRESH_LIVE_EVENT" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(resolveDeferredStream).not.toBeNull();
    const refreshB = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    // Newer Refresh succeeds (advancing latestAuthSeq past deferred stream's connect seq)
    await act(async () => {
      refreshB!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("REFRESH_LIVE_EVENT");

    // Stale deferred stream now returns 401 -> MUST NOT wipe REFRESH_LIVE_EVENT or halt polling!
    await act(async () => {
      resolveDeferredStream!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("REFRESH_LIVE_EVENT");
    const callsBeforePoll = bSampleCalls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5500);
    });
    expect(bSampleCalls).toBeGreaterThan(callsBeforePoll);

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part C: SSE seeds bucket before /samples selects a distinct deserialized copy AND another bucket
    // shares the same (source_id, target_id, event_id) -> ONLY the selected bucket's row is active.
    let resolveSamplesC: ((res: Response) => void) | null = null;
    let streamCtrlC: ReadableStreamDefaultController<Uint8Array> | null = null;
    const fetchC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            streamCtrlC = ctrl;
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return new Promise<Response>((resolve) => {
          resolveSamplesC = resolve;
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchC);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCtrlC).not.toBeNull();
    expect(resolveSamplesC).not.toBeNull();

    // Seed demo.dup via SSE FIRST so mergeSampleBuckets retains the SSE object reference
    await act(async () => {
      enqueue(streamCtrlC!, "event", {
        event_id: "shared-id",
        event_type: "demo.dup",
        source_id: "src",
        target_id: "tgt",
        timestamp: "2026-12-24T00:10:00Z",
        event: {
          event_id: "shared-id",
          event_type: "demo.dup",
          source_id: "src",
          target_id: "tgt",
          timestamp: "2026-12-24T00:10:00Z",
          data: { origin: "SSE_OBJECT" },
        },
      });
      await vi.advanceTimersByTimeAsync(20);
    });

    // Now /samples resolves with a separately deserialized copy for demo.dup PLUS demo.other with identical IDs
    await act(async () => {
      resolveSamplesC!(
        jsonResponse({
          samples: {
            "demo.dup": [
              {
                event_id: "shared-id",
                event_type: "demo.dup",
                source_id: "src",
                target_id: "tgt",
                timestamp: "2026-12-24T00:10:00Z",
                data: { origin: "SAMPLES_COPY" },
              },
            ],
            "demo.other": [
              {
                event_id: "shared-id",
                event_type: "demo.other",
                source_id: "src",
                target_id: "tgt",
                timestamp: "2026-12-24T00:10:00Z",
                data: { origin: "OTHER_BUCKET" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });

    const buttonsC = Array.from(container.querySelectorAll("button.nav-btn"));
    const dupRow = buttonsC.find((b) => b.textContent?.includes("demo.dup"));
    const otherRow = buttonsC.find((b) => b.textContent?.includes("demo.other"));
    expect(dupRow?.className).toContain("active");
    expect(otherRow?.className).not.toContain("active");
  });

  it("separates session vs raw auth watermarks, scopes restricted handshake seq, and restarts SSE after stale auth errors", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A (P2 #1): Newer /schemas 200 supersedes older /schemas 401 without clearing live events or stopping SSE
    const notifyA = vi.fn();
    let initialSchemasDoneA = false;
    const deferredSchemasA: ((res: Response) => void)[] = [];
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({
          samples: {
            "demo.live": [
              {
                event_id: "live-a1",
                event_type: "demo.live",
                source_id: "src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { ok: "KEEP_LIVE_A" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        if (!initialSchemasDoneA) {
          initialSchemasDoneA = true;
          return jsonResponse({ type_catalog: { types: [] } });
        }
        return new Promise<Response>((resolve) => {
          deferredSchemasA.push(resolve);
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={notifyA} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("KEEP_LIVE_A");

    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click(); // Refresh #1 -> /schemas #1 (older)
      refreshA!.click(); // Refresh #2 -> /schemas #2 (newer)
      await vi.advanceTimersByTimeAsync(20);
    });
    expect(deferredSchemasA.length).toBe(2);

    // Resolve newer /schemas #2 with 200 first, then older /schemas #1 with 401 -> MUST ignore stale 401
    await act(async () => {
      deferredSchemasA[1](jsonResponse({ type_catalog: { types: [] } }));
      await Promise.resolve();
      deferredSchemasA[0](jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(notifyA).not.toHaveBeenCalled();
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("KEEP_LIVE_A");
    expect(container.textContent).toContain("Live Captured Events (1)");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B (P2 #2): Delayed restricted SSE handshake uses its own connect seq so newer /schemas 401 is honored
    const notifyB = vi.fn();
    let resolveStreamB: ((res: Response) => void) | null = null;
    let resolveSchemasB: ((res: Response) => void) | null = null;
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return new Promise<Response>((resolve) => {
          resolveStreamB = resolve;
        });
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({ error: "Forbidden" }, 403);
      }
      if (url === "/api/v1/schemas") {
        return new Promise<Response>((resolve) => {
          resolveSchemasB = resolve;
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={notifyB} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(resolveStreamB).not.toBeNull();
    expect(resolveSchemasB).not.toBeNull();

    // Deferred stream (seq=2) now delivers restricted connected frame while /schemas (seq=3) is still pending
    await act(async () => {
      const stream = new ReadableStream<Uint8Array>({
        start(ctrl) {
          enqueue(ctrl, "connected", { role: "member", can_view_events: false });
        },
      });
      resolveStreamB!({ ok: true, status: 200, body: stream } as unknown as Response);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Restricted");

    // Pending /schemas (seq=3) returns 401 -> MUST be honored (not suppressed by older seq=2 connected frame)
    await act(async () => {
      resolveSchemasB!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(notifyB).toHaveBeenCalledWith(expect.any(String), true);
    expect(container.textContent).not.toContain("Restricted");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part C (P2 #3): Stale SSE 401 preserves recovered samples AND next manual Refresh restarts SSE to Live
    let streamCallsC = 0;
    let resolveDeferredStreamC: ((res: Response) => void) | null = null;
    const fetchC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamCallsC += 1;
        if (streamCallsC === 1) {
          return new Promise<Response>((resolve) => {
            resolveDeferredStreamC = resolve;
          });
        }
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({
          samples: {
            "demo.fresh": [
              {
                event_id: "fresh-c1",
                event_type: "demo.fresh",
                source_id: "src",
                timestamp: "2026-12-24T00:05:00Z",
                data: { ok: "RESTART_SSE_LIVE" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchC);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCallsC).toBe(1);
    expect(resolveDeferredStreamC).not.toBeNull();

    const refreshC = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshC!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("RESTART_SSE_LIVE");

    // Stale stream #1 fails with 401 -> preserves RESTART_SSE_LIVE, terminates stream #1
    await act(async () => {
      resolveDeferredStreamC!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("RESTART_SSE_LIVE");
    expect(container.querySelector(".badge.b-ok")).toBeNull();

    // Next manual Refresh MUST restart SSE (#2) and restore the Live badge
    await act(async () => {
      refreshC!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCallsC).toBe(2);
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("RESTART_SSE_LIVE");
  });

  it("clears raw data on 401 after schema 200, reauths restricted SSE on newer poll 200, rejects pre-failure schemas, and loads catalog after superseded initial 401", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A (P1): Refresh #1's /schemas 200 (member-level) must NOT suppress Refresh #2's /samples 401 raw denial
    let initialDoneA = false;
    let streamCallsA = 0;
    const deferredSamplesA: ((res: Response) => void)[] = [];
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamCallsA += 1;
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", {
              role: streamCallsA === 1 ? "operator" : "member",
              can_view_events: streamCallsA === 1,
            });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        if (!initialDoneA) {
          initialDoneA = true;
          return jsonResponse({
            samples: {
              "demo.raw": [
                {
                  event_id: "raw-a1",
                  event_type: "demo.raw",
                  source_id: "src",
                  timestamp: "2026-12-24T00:00:00Z",
                  data: { secret: "RAW_SHOULD_CLEAR" },
                },
              ],
            },
          });
        }
        return new Promise<Response>((resolve) => {
          deferredSamplesA.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.doc",
                sample: { event_type: "demo.doc", data: { safe: "SAFE_DOC_A" } },
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("RAW_SHOULD_CLEAR");
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");

    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click(); // Refresh #1 /samples (seq=4)
      refreshA!.click(); // Refresh #2 /samples (seq=5)
      await Promise.resolve();
    });
    expect(deferredSamplesA.length).toBe(2);

    // Refresh #1 /samples (seq=4) succeeds and its /schemas (seq=6) resolves 200 OK
    await act(async () => {
      deferredSamplesA[0](jsonResponse({ samples: {} }));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("RAW_SHOULD_CLEAR");

    // Refresh #2 /samples (seq=5) now returns 401 -> MUST clear RAW_SHOULD_CLEAR and revoke Live badge!
    await act(async () => {
      deferredSamplesA[1](jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("RAW_SHOULD_CLEAR");
    expect(container.textContent).toContain("Live Captured Events (0)");
    expect(container.textContent).toContain("SAFE_DOC_A");
    expect(container.querySelector(".badge.b-ok")).toBeNull();

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B (P2 #2): Newer 5s fallback poll returning 200 after a restricted SSE retry MUST reauth SSE
    let streamCallsB = 0;
    let sampleCallsB = 0;
    let resolveRetryStreamB: ((res: Response) => void) | null = null;
    let resolveFallbackPollB: ((res: Response) => void) | null = null;
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamCallsB += 1;
        if (streamCallsB === 1) {
          return jsonResponse({ error: "Service Unavailable" }, 503);
        }
        if (streamCallsB === 2) {
          return new Promise<Response>((resolve) => {
            resolveRetryStreamB = resolve;
          });
        }
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        sampleCallsB += 1;
        if (sampleCallsB === 1) {
          return jsonResponse({ samples: {} });
        }
        if (sampleCallsB === 2) {
          return new Promise<Response>((resolve) => {
            resolveFallbackPollB = resolve;
          });
        }
        return jsonResponse({
          samples: {
            "demo.poll": [
              {
                event_id: "poll-b1",
                event_type: "demo.poll",
                source_id: "src",
                timestamp: "2026-12-24T00:05:00Z",
                data: { ok: "POLL_RECOVERED" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await Promise.resolve();
    });
    await act(async () => {
      // Advance 5200ms: SSE retry #2 starts around 1.1-1.9s (before 5s poll #2 at 5.0s!)
      await vi.advanceTimersByTimeAsync(5200);
    });
    expect(streamCallsB).toBe(2);
    expect(resolveRetryStreamB).not.toBeNull();
    expect(resolveFallbackPollB).not.toBeNull();

    // SSE retry #2 delivers restricted handshake BEFORE newer 5s poll #2 resolves
    await act(async () => {
      const restrictedStream = new ReadableStream<Uint8Array>({
        start(ctrl) {
          enqueue(ctrl, "connected", { role: "member", can_view_events: false });
        },
      });
      resolveRetryStreamB!({ ok: true, status: 200, body: restrictedStream } as unknown as Response);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("Restricted");

    // Newer 5s poll #2 resolves 200 OK -> MUST restart SSE (#3) and restore genuine Live badge!
    await act(async () => {
      resolveFallbackPollB!(
        jsonResponse({
          samples: {
            "demo.poll": [
              {
                event_id: "poll-b1",
                event_type: "demo.poll",
                source_id: "src",
                timestamp: "2026-12-24T00:05:00Z",
                data: { ok: "POLL_RECOVERED" },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCallsB).toBe(3);
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("demo.poll");
    const pollBtn = Array.from(container.querySelectorAll("button.nav-btn")).find((b) =>
      b.textContent?.includes("demo.poll"),
    ) as HTMLButtonElement | undefined;
    expect(pollBtn).toBeDefined();
    await act(async () => {
      pollBtn!.click();
    });
    expect(container.textContent).toContain("POLL_RECOVERED");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part C (P2 #3): Pre-failure /schemas 200 arriving after 401 + newer recovery 200 MUST NOT overwrite catalog
    let initialSchemasDoneC = false;
    const deferredSchemasC: ((res: Response) => void)[] = [];
    const fetchC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return jsonResponse({ error: "Not Found" }, 404);
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({ samples: {} });
      }
      if (url === "/api/v1/schemas") {
        if (!initialSchemasDoneC) {
          initialSchemasDoneC = true;
          return jsonResponse({ type_catalog: { types: [] } });
        }
        return new Promise<Response>((resolve) => {
          deferredSchemasC.push(resolve);
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchC);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    const refreshC = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshC!.click(); // #1 (oldest, pre-failure)
      refreshC!.click(); // #2 (middle, 401)
      refreshC!.click(); // #3 (newest, recovered 200)
      await vi.advanceTimersByTimeAsync(20);
    });
    expect(deferredSchemasC.length).toBe(3);

    await act(async () => {
      // Middle returns 401
      deferredSchemasC[1](jsonResponse({ error: "Unauthorized" }, 401));
      await Promise.resolve();
      // Newest recovers with 200
      deferredSchemasC[2](
        jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.recovered_catalog",
                sample: { event_type: "demo.recovered_catalog", data: { v: 2 } },
              },
            ],
          },
        }),
      );
      await Promise.resolve();
      // Oldest pre-failure response resolves last -> MUST be rejected!
      deferredSchemasC[0](
        jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.stale_prefailure",
                sample: { event_type: "demo.stale_prefailure", data: { v: 1 } },
              },
            ],
          },
        }),
      );
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("demo.recovered_catalog");
    expect(container.textContent).not.toContain("demo.stale_prefailure");

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part D (P2 #4): Superseded initial /samples 401 after authorized SSE connected MUST still load /schemas
    const notifyD = vi.fn();
    let resolveInitialSamplesD: ((res: Response) => void) | null = null;
    let schemasCallsD = 0;
    const fetchD = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        const stream = new ReadableStream<Uint8Array>({
          start(ctrl) {
            enqueue(ctrl, "connected", { role: "operator", can_view_events: true });
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/samples") {
        return new Promise<Response>((resolve) => {
          resolveInitialSamplesD = resolve;
        });
      }
      if (url === "/api/v1/schemas") {
        schemasCallsD += 1;
        return jsonResponse({
          type_catalog: {
            types: [
              {
                type_id: "demo.catalog_after_stale_401",
                sample: { event_type: "demo.catalog_after_stale_401", data: { ok: true } },
              },
            ],
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchD);

    await act(async () => {
      root.render(<EventsView notify={notifyD} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(resolveInitialSamplesD).not.toBeNull();
    expect(schemasCallsD).toBe(0);

    // Delayed initial /samples (seq=1) now returns 401 (superseded by seq=2 authorized SSE)
    await act(async () => {
      resolveInitialSamplesD!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(notifyD).not.toHaveBeenCalled();
    expect(schemasCallsD).toBe(1);
    expect(container.querySelector(".badge.b-ok")?.textContent).toContain("Live");
    expect(container.textContent).toContain("demo.catalog_after_stale_401");
  });

  it("keeps fallback polling during stalled SSE reauth, avoids aborting in-flight reauth, and shows Restricted on raw SSE denial", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    const enqueue = (
      ctrl: ReadableStreamDefaultController<Uint8Array>,
      evName: string,
      payload: any,
    ) => {
      ctrl.enqueue(encoder.encode(`event: ${evName}\ndata: ${JSON.stringify(payload)}\n\n`));
    };

    // Part A (P2 #1): Fallback polling keeps ticking every 5s even while replacement SSE stalls in connecting
    let streamCallsA = 0;
    let sampleCallsA = 0;
    let resolveInitialStreamA: ((res: Response) => void) | null = null;
    const fetchA = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamCallsA += 1;
        if (streamCallsA === 1) {
          return new Promise<Response>((resolve) => {
            resolveInitialStreamA = resolve;
          });
        }
        // Replacement stream stalls indefinitely in connecting
        return new Promise<Response>(() => {});
      }
      if (url === "/api/v1/samples") {
        sampleCallsA += 1;
        return jsonResponse({
          samples: {
            "demo.keeppolling": [
              {
                event_id: `kp-${sampleCallsA}`,
                event_type: "demo.keeppolling",
                source_id: "src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { tick: sampleCallsA },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchA);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await Promise.resolve();
    });
    const refreshA = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshA!.click();
      await vi.advanceTimersByTimeAsync(50);
    });
    // Stale stream #1 fails with 401 -> first 5s poll restarts SSE (#2, stalled in connecting)
    await act(async () => {
      resolveInitialStreamA!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    const callsBeforePollingA = sampleCallsA;
    await act(async () => {
      // Advance 15.5s: MUST fire 3 polls even though replacement SSE #2 stays in connecting!
      await vi.advanceTimersByTimeAsync(15500);
    });
    expect(streamCallsA).toBe(2);
    expect(sampleCallsA - callsBeforePollingA).toBeGreaterThanOrEqual(3);

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part B (P2 #2): Concurrent /samples 200 MUST NOT abort an SSE reauth already started by onConnected
    let streamCallsB = 0;
    let initialSamplesDoneB = false;
    let resolveInitialStreamB: ((res: Response) => void) | null = null;
    const deferredSamplesB: ((res: Response) => void)[] = [];
    const fetchB = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        streamCallsB += 1;
        if (streamCallsB === 1) {
          return new Promise<Response>((resolve) => {
            resolveInitialStreamB = resolve;
          });
        }
        // Replacement SSE #2 stays connecting while concurrent poll settles
        return new Promise<Response>(() => {});
      }
      if (url === "/api/v1/samples") {
        if (!initialSamplesDoneB) {
          initialSamplesDoneB = true;
          return jsonResponse({ samples: {} });
        }
        return new Promise<Response>((resolve) => {
          deferredSamplesB.push(resolve);
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchB);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    const refreshB = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Refresh"),
    );
    await act(async () => {
      refreshB!.click(); // Refresh #1
      refreshB!.click(); // Refresh #2
      await Promise.resolve();
    });
    expect(deferredSamplesB.length).toBe(2);

    // Refresh #1 succeeds (latestRawAuthSeq > stream #1 seq), then delayed stream #1 delivers restricted frame
    // -> onConnected starts replacement SSE #2
    await act(async () => {
      deferredSamplesB[0](jsonResponse({ samples: {} }));
      await Promise.resolve();
      const restrictedStream = new ReadableStream<Uint8Array>({
        start(ctrl) {
          enqueue(ctrl, "connected", { role: "member", can_view_events: false });
        },
      });
      resolveInitialStreamB!({ ok: true, status: 200, body: restrictedStream } as unknown as Response);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCallsB).toBe(2);

    // Refresh #2 now resolves 200 OK -> MUST NOT abort replacement SSE #2 with a 3rd stream call!
    await act(async () => {
      deferredSamplesB[1](jsonResponse({ samples: {} }));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(streamCallsB).toBe(2);

    await act(async () => {
      root.unmount();
    });
    root = createRoot(container);

    // Part C (P3): Raw SSE 401 after /samples (seq=1) and /schemas (seq=3) clears raw data and shows Restricted badge (not Polling)
    let resolveStreamC: ((res: Response) => void) | null = null;
    const fetchC = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/stream") {
        return new Promise<Response>((resolve) => {
          resolveStreamC = resolve;
        });
      }
      if (url === "/api/v1/samples") {
        return jsonResponse({
          samples: {
            "demo.secret": [
              {
                event_id: "sec-c1",
                event_type: "demo.secret",
                source_id: "src",
                timestamp: "2026-12-24T00:00:00Z",
                data: { secret: "CLEAR_ON_RAW_SSE_401" },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/schemas") {
        return jsonResponse({ type_catalog: { types: [] } });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchC);

    await act(async () => {
      root.render(<EventsView notify={vi.fn()} />);
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).toContain("CLEAR_ON_RAW_SSE_401");
    expect(resolveStreamC).not.toBeNull();

    // Intervening stream (seq=2) returns 401 after /schemas (seq=3) succeeded -> raw denied, badge MUST say Restricted
    await act(async () => {
      resolveStreamC!(jsonResponse({ error: "Unauthorized" }, 401));
      await vi.advanceTimersByTimeAsync(50);
    });
    expect(container.textContent).not.toContain("CLEAR_ON_RAW_SSE_401");
    expect(container.textContent).toContain("Restricted");
    expect(container.textContent).not.toContain("Polling");
  });
});
