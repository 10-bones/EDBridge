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

function setInputValue(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

const ADMIN_USER: AuthUser = {
  user_id: "u-admin",
  username: "admin",
  role: "admin",
};

const MEMBER_USER: AuthUser = {
  user_id: "u-member",
  username: "member",
  role: "member",
  memberships: {},
};

describe("DashboardView SSE live updates, polling fallback, and delivery reconciliation", () => {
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

  it("shows Live badge when /api/v1/stream emits connected", async () => {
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
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries")) return jsonResponse({ deliveries: [] });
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

  it("falls back to Polling and retries SSE after transient HTTP 503", async () => {
    vi.useFakeTimers();
    const encoder = new TextEncoder();
    let streamCalls = 0;

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        streamCalls += 1;
        if (streamCalls === 1) {
          return { ok: false, status: 503, body: null } as unknown as Response;
        }
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(
              encoder.encode(
                'event: connected\ndata: {"role":"admin","can_view_events":true}\n\n',
              ),
            );
          },
        });
        return { ok: true, status: 200, body: stream } as unknown as Response;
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
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries")) return jsonResponse({ deliveries: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(container.textContent).toContain("FallbackBridge");
    expect(container.textContent).toContain("Polling");
    expect(streamCalls).toBe(1);

    // Advance past jittered reconnect delay (max 1500 * 1.25 = 1875ms) -> reconnects and turns Live
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2200);
    });
    expect(streamCalls).toBeGreaterThanOrEqual(2);
    expect(container.textContent).toContain("Live");
  });

  it("stops polling and aborts SSE permanently on 401 unauthorized", async () => {
    vi.useFakeTimers();
    let aborted = false;
    let statusCalls = 0;

    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/stream") {
        opts?.signal?.addEventListener("abort", () => {
          aborted = true;
        });
        return { ok: false, status: 401, body: null } as unknown as Response;
      }
      if (url === "/api/v1/status") {
        statusCalls += 1;
        return jsonResponse({ error: "Unauthorized" }, 401);
      }
      return jsonResponse({ error: "Unauthorized" }, 401);
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });
    await act(async () => {
      await Promise.resolve();
    });

    const initialCalls = statusCalls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15000);
    });

    expect(statusCalls).toBe(initialCalls);
    expect(aborted || fetchMock.mock.calls.filter(([u]) => u === "/api/v1/stream").length === 1).toBe(true);
  });

  it("shows optional external_message_id input only for update_key deliveries and sends it on mark_delivered", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/stream") {
        return { ok: false, status: 404, body: null } as unknown as Response;
      }
      if (url === "/api/v1/status") {
        return jsonResponse({
          name: "ED-Bridge",
          version: "3.2.0",
          uptime_seconds: 42,
          plugins: 6,
          targets: 2,
          routes: 1,
          timers: 1,
          pending_retries: 0,
          dead_letters: 0,
          uncertain_deliveries: 2,
        });
      }
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries?limit=")) {
        return jsonResponse({
          deliveries: [
            {
              delivery_id: "del-upd",
              route_id: "r1",
              destination_id: "discord_main",
              status: "uncertain",
              update_key: "board",
              attempts: 1,
              max_attempts: 4,
              next_retry_at: null,
              last_error: "connection dropped after POST",
            },
            {
              delivery_id: "del-create",
              route_id: "r1",
              destination_id: "discord_main",
              status: "uncertain",
              update_key: null,
              attempts: 1,
              max_attempts: 4,
              next_retry_at: null,
              last_error: "connection dropped after POST",
            },
          ],
        });
      }
      if (url === "/api/v1/deliveries/del-upd/reconcile" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          outcome: "delivered",
          external_message_id: "1234567890",
          external_message_id_bound: true,
        });
      }
      if (url === "/api/v1/deliveries/del-create/reconcile" && opts?.method === "POST") {
        return jsonResponse({ ok: true, outcome: "delivered" });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });

    const extInput = container.querySelector<HTMLInputElement>("#reconcile-ext-id-del-upd");
    expect(extInput).not.toBeNull();
    expect(container.querySelector("#reconcile-ext-id-del-create")).toBeNull();

    await act(async () => {
      setInputValue(extInput!, "  1234567890  ");
    });

    const markBtn = container.querySelector<HTMLButtonElement>("#reconcile-delivered-del-upd");
    expect(markBtn).not.toBeNull();
    await act(async () => {
      markBtn!.click();
    });

    const reconcileCall = fetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/deliveries/del-upd/reconcile",
    );
    expect(reconcileCall).toBeDefined();
    expect(JSON.parse(String(reconcileCall![1]?.body))).toEqual({
      action: "mark_delivered",
      external_message_id: "1234567890",
    });
    expect(notify).toHaveBeenCalledWith("Marked as delivered (message ID bound)");
    expect(extInput!.value).toBe("");
  });

  it("omits external_message_id on Resend and disables reconciliation controls for non-admins", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/stream") {
        return { ok: false, status: 404, body: null } as unknown as Response;
      }
      if (url === "/api/v1/status") return jsonResponse({ name: "ED-Bridge", version: "3.2.0", uptime_seconds: 10 });
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries?limit=")) {
        return jsonResponse({
          deliveries: [
            {
              delivery_id: "del-1",
              route_id: "r1",
              destination_id: "discord_main",
              status: "uncertain",
              update_key: "board",
              attempts: 1,
              max_attempts: 4,
              next_retry_at: null,
              last_error: "ambiguous",
            },
          ],
        });
      }
      if (url === "/api/v1/deliveries/del-1/reconcile" && opts?.method === "POST") {
        return jsonResponse({ ok: true, outcome: "delivered" });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    // 1) Admin typing an ID then clicking Resend must NOT include external_message_id
    await act(async () => {
      root.render(<DashboardView notify={notify} user={ADMIN_USER} />);
    });
    const extInput = container.querySelector<HTMLInputElement>("#reconcile-ext-id-del-1")!;
    await act(async () => {
      setInputValue(extInput, "999");
    });
    await act(async () => {
      container.querySelector<HTMLButtonElement>("#reconcile-resend-del-1")!.click();
    });
    const resendCall = fetchMock.mock.calls.find(
      ([url]) => url === "/api/v1/deliveries/del-1/reconcile",
    );
    expect(JSON.parse(String(resendCall![1]?.body))).toEqual({ action: "resend" });
    expect(notify).toHaveBeenCalledWith("Delivery resent");

    // 2) Non-admin sees disabled reconcile controls
    await act(async () => {
      root.render(<DashboardView notify={notify} user={MEMBER_USER} />);
    });
    expect(container.querySelector<HTMLButtonElement>("#reconcile-resend-del-1")!.disabled).toBe(true);
    expect(container.querySelector<HTMLButtonElement>("#reconcile-delivered-del-1")!.disabled).toBe(true);
    expect(container.querySelector<HTMLInputElement>("#reconcile-ext-id-del-1")!.disabled).toBe(true);
  });

  it("enforces per-row campaign card.send permission and ignores stale load after unmount", async () => {
    let resolveDeliveries!: (res: Response) => void;
    const deliveriesDeferred = new Promise<Response>((resolve) => {
      resolveDeliveries = resolve;
    });
    const onCountsChange = vi.fn();

    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") return { ok: false, status: 404 } as Response;
      if (url === "/api/v1/status") return jsonResponse({ name: "ED-Bridge", version: "3.5.1" });
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries")) return deliveriesDeferred;
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const scopedMember: AuthUser = {
      user_id: "u-scoped",
      username: "scoped",
      role: "member",
      memberships: {
        c1: {
          campaign_id: "c1",
          permissions: ["campaign.view", "card.send"],
          allowed_targets: [],
          allowed_destinations: [],
        },
        c2: {
          campaign_id: "c2",
          permissions: ["campaign.view"],
          allowed_targets: [],
          allowed_destinations: [],
        },
      },
    };

    await act(async () => {
      root.render(
        <DashboardView notify={vi.fn()} user={scopedMember} onCountsChange={onCountsChange} />,
      );
    });
    // Unmount before /api/v1/deliveries resolves -> stale response must NOT invoke onCountsChange
    await act(async () => {
      root.unmount();
    });
    resolveDeliveries(
      jsonResponse({
        counts: { pending: 5, dead_letter: 1, uncertain: 0 },
        deliveries: [],
      }),
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(onCountsChange).not.toHaveBeenCalled();

    // Remount with immediate deliveries across c1 and c2 -> per-row button enablement
    root = createRoot(container);
    const immediateFetch = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") return { ok: false, status: 404 } as Response;
      if (url === "/api/v1/status") return jsonResponse({ name: "ED-Bridge", version: "3.5.1" });
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/timers") return jsonResponse({ timers: [] });
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      if (url.startsWith("/api/v1/deliveries")) {
        return jsonResponse({
          counts: { pending: 2, dead_letter: 0, uncertain: 0 },
          deliveries: [
            {
              delivery_id: "d-c1",
              route_id: "r1",
              campaign_id: "c1",
              destination_id: "dest1",
              status: "pending",
              attempts: 1,
              max_attempts: 3,
            },
            {
              delivery_id: "d-c2",
              route_id: "r2",
              campaign_id: "c2",
              destination_id: "dest2",
              status: "pending",
              attempts: 1,
              max_attempts: 3,
            },
          ],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", immediateFetch);

    await act(async () => {
      root.render(<DashboardView notify={vi.fn()} user={scopedMember} />);
    });
    const retryBtns = Array.from(container.querySelectorAll("button")).filter((b) =>
      b.textContent?.includes("Retry Now"),
    ) as HTMLButtonElement[];
    const dismissBtns = Array.from(container.querySelectorAll("button")).filter((b) =>
      b.textContent?.includes("Dismiss"),
    ) as HTMLButtonElement[];
    expect(retryBtns.length).toBe(2);
    expect(retryBtns[0].disabled).toBe(false);
    expect(retryBtns[1].disabled).toBe(true);
    expect(dismissBtns[0].disabled).toBe(false);
    expect(dismissBtns[1].disabled).toBe(true);
  });
});
