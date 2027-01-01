// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DeliveriesView } from "../DeliveriesView";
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

describe("DeliveriesView observability, filtering, non-retryable, and 409 handling", () => {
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

  it("shows Live badge, non-retryable disabled retry, expandable metadata, and history provenance", async () => {
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode('event: connected\ndata: {"role":"admin","can_view_events":true}\n\n'),
        );
      },
    });

    const onCountsChange = vi.fn();
    const fetchMock = vi.fn(async (url: string) => {
      if (url === "/api/v1/stream") {
        return { ok: true, status: 200, body: stream } as unknown as Response;
      }
      if (url === "/api/v1/routes") {
        return jsonResponse({ routes: [{ route_id: "r_alerts" }, { route_id: "r_digest" }] });
      }
      if (url === "/api/v1/campaigns") {
        return jsonResponse({ campaigns: [{ campaign_id: "c1", name: "Ops Alerts" }] });
      }
      if (url.startsWith("/api/v1/deliveries")) {
        return jsonResponse({
          counts: { pending: 1, dead_letter: 1, uncertain: 0 },
          deliveries: [
            {
              delivery_id: "del-budget",
              route_id: "r_digest",
              campaign_id: "c1",
              destination_id: "d_discord",
              status: "dead_letter",
              non_retryable: true,
              attempts: 1,
              max_attempts: 1,
              next_retry_at: null,
              last_error: "Template budget exceeded",
              seq: 3,
              lease_generation: 1,
              update_key: "uk-1",
              idempotency_key: "ik-1",
              created_at: "2026-12-28T10:00:00+00:00",
              updated_at: "2026-12-28T10:01:00+00:00",
              message: { title: "Template budget exceeded" },
              events: [{ target_id: "t1", metadata: { _provenance_targets: ["t1", "t2"] } }],
            },
            {
              delivery_id: "del-pending",
              route_id: "r_alerts",
              campaign_id: "c1",
              destination_id: "d_hook",
              status: "pending",
              non_retryable: false,
              attempts: 2,
              max_attempts: 5,
              next_retry_at: "2026-12-28T10:05:00+00:00",
              last_error: "HTTP 502",
              seq: 2,
              lease_generation: 0,
              created_at: "2026-12-28T10:00:00+00:00",
              updated_at: "2026-12-28T10:02:00+00:00",
              message: { title: "Alert" },
              events: [],
            },
          ],
        });
      }
      if (url.startsWith("/api/v1/history")) {
        return jsonResponse({
          history: [
            {
              run_id: "run-42",
              route_id: "r_alerts",
              campaign_id: "c1",
              targets_json: JSON.stringify(["t1", "t2"]),
              trigger_mode: "event_driven",
              status: "ok",
              events_in: 3,
              messages_out: 1,
              duration_ms: 14.5,
              triggered_by: "system",
              error: null,
              created_at: "2026-12-28T10:03:00+00:00",
            },
          ],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(
        <DeliveriesView notify={vi.fn()} user={ADMIN_USER} onCountsChange={onCountsChange} />,
      );
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 25));
    });

    expect(container.textContent).toContain("Live");
    expect(container.textContent).toContain("non-retryable");
    expect(onCountsChange).toHaveBeenCalledWith({ pending: 1, dead_letter: 1, uncertain: 0 });

    const budgetRetryBtn = container.querySelector(
      "#outbox-retry-del-budget",
    ) as HTMLButtonElement | null;
    const budgetDismissBtn = container.querySelector(
      "#outbox-dismiss-del-budget",
    ) as HTMLButtonElement | null;
    const pendingRetryBtn = container.querySelector(
      "#outbox-retry-del-pending",
    ) as HTMLButtonElement | null;
    expect(budgetRetryBtn?.disabled).toBe(true);
    expect(budgetDismissBtn?.disabled).toBe(false);
    expect(pendingRetryBtn?.disabled).toBe(false);

    // Expand budget row to inspect metadata & provenance targets
    const firstDataRow = container.querySelector("tbody tr.data-row") as HTMLElement;
    await act(async () => {
      firstDataRow.click();
    });
    expect(container.textContent).toContain("seq=3 · lease_gen=1");
    expect(container.textContent).toContain("uk-1");
    expect(container.textContent).toContain("ik-1");
    expect(container.textContent).toContain("t1");
    expect(container.textContent).toContain("t2");

    // Switch to Run History tab and verify campaign + provenance target chips
    const histTab = Array.from(container.querySelectorAll("button.tab")).find((b) =>
      b.textContent?.includes("Run History"),
    ) as HTMLButtonElement;
    await act(async () => {
      histTab.click();
    });
    expect(container.textContent).toContain("r_alerts");
    expect(container.textContent).toContain("c1");
    expect(container.textContent).toContain("t1");
    expect(container.textContent).toContain("t2");
    expect(container.textContent).toContain("14.5 ms");
  });

  it("shows conflict banner and refreshes when retry returns 409 Conflict", async () => {
    let deliveriesFetchCount = 0;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/stream") return { ok: false, status: 404 } as Response;
      if (url === "/api/v1/routes") return jsonResponse({ routes: [{ route_id: "r1" }] });
      if (url === "/api/v1/campaigns") return jsonResponse({ campaigns: [] });
      if (url.startsWith("/api/v1/deliveries?")) {
        deliveriesFetchCount += 1;
        return jsonResponse({
          counts: { pending: 1, dead_letter: 0, uncertain: 0 },
          deliveries: [
            {
              delivery_id: "del-race",
              route_id: "r1",
              campaign_id: "c1",
              destination_id: "d1",
              status: "pending",
              non_retryable: false,
              attempts: 1,
              max_attempts: 5,
              next_retry_at: "2026-12-28T10:05:00+00:00",
              last_error: "Timeout",
              message: {},
              events: [],
            },
          ],
        });
      }
      if (url === "/api/v1/deliveries/del-race/retry" && opts?.method === "POST") {
        return jsonResponse(
          { error: "Delivery changed concurrently; refresh and retry" },
          409,
        );
      }
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DeliveriesView notify={notify} user={ADMIN_USER} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 25));
    });

    const beforeCount = deliveriesFetchCount;
    const retryBtn = container.querySelector("#outbox-retry-del-race") as HTMLButtonElement;
    await act(async () => {
      retryBtn.click();
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 25));
    });

    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "Delivery changed concurrently",
    );
    expect(notify).toHaveBeenCalledWith("Delivery changed concurrently; refresh and retry", true);
    expect(deliveriesFetchCount).toBeGreaterThan(beforeCount);
  });

  it("sends status, route, campaign, and destination filters as query params", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn(async (url: string) => {
      requestedUrls.push(url);
      if (url === "/api/v1/stream") return { ok: false, status: 404 } as Response;
      if (url === "/api/v1/routes") return jsonResponse({ routes: [{ route_id: "r_ops" }] });
      if (url === "/api/v1/campaigns") {
        return jsonResponse({ campaigns: [{ campaign_id: "c_ops", name: "Ops" }] });
      }
      if (url.startsWith("/api/v1/deliveries")) {
        return jsonResponse({
          counts: { pending: 0, dead_letter: 0, uncertain: 0 },
          deliveries: [],
        });
      }
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<DeliveriesView notify={vi.fn()} user={ADMIN_USER} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    const statusSel = container.querySelector('select[aria-label="Outbox Status"]') as HTMLSelectElement;
    const routeSel = container.querySelector('select[aria-label="Route Filter"]') as HTMLSelectElement;
    const campSel = container.querySelector('select[aria-label="Campaign Filter"]') as HTMLSelectElement;
    await act(async () => {
      statusSel.value = "dead_letter";
      statusSel.dispatchEvent(new Event("change", { bubbles: true }));
      routeSel.value = "r_ops";
      routeSel.dispatchEvent(new Event("change", { bubbles: true }));
      campSel.value = "c_ops";
      campSel.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    expect(
      requestedUrls.some(
        (u) =>
          u.startsWith("/api/v1/deliveries?") &&
          u.includes("status=dead_letter") &&
          u.includes("route_id=r_ops") &&
          u.includes("campaign_id=c_ops"),
      ),
    ).toBe(true);
    expect(
      requestedUrls.some(
        (u) =>
          u.startsWith("/api/v1/history?") &&
          u.includes("route_id=r_ops") &&
          u.includes("campaign_id=c_ops"),
      ),
    ).toBe(true);
  });

  it("enforces per-row campaign RBAC, exposes ARIA tab/expand roles, and decouples outbox-only filters", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn(async (url: string) => {
      requestedUrls.push(url);
      if (url === "/api/v1/stream") return { ok: false, status: 404 } as Response;
      if (url === "/api/v1/routes") return jsonResponse({ routes: [] });
      if (url === "/api/v1/campaigns") return jsonResponse({ campaigns: [] });
      if (url.startsWith("/api/v1/deliveries")) {
        return jsonResponse({
          counts: { pending: 2, dead_letter: 0, uncertain: 0 },
          deliveries: [
            {
              delivery_id: "del-c1",
              route_id: "r1",
              campaign_id: "c1",
              destination_id: "d1",
              status: "pending",
              attempts: 1,
              max_attempts: 3,
              message: {},
              events: [],
            },
            {
              delivery_id: "del-c2",
              route_id: "r2",
              campaign_id: "c2",
              destination_id: "d2",
              status: "pending",
              attempts: 1,
              max_attempts: 3,
              message: {},
              events: [],
            },
          ],
        });
      }
      if (url.startsWith("/api/v1/history")) return jsonResponse({ history: [] });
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
      root.render(<DeliveriesView notify={vi.fn()} user={scopedMember} />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    // Per-row campaign RBAC: c1 enabled, c2 disabled
    expect(container.querySelector<HTMLButtonElement>("#outbox-retry-del-c1")?.disabled).toBe(false);
    expect(container.querySelector<HTMLButtonElement>("#outbox-dismiss-del-c1")?.disabled).toBe(false);
    expect(container.querySelector<HTMLButtonElement>("#outbox-retry-del-c2")?.disabled).toBe(true);
    expect(container.querySelector<HTMLButtonElement>("#outbox-dismiss-del-c2")?.disabled).toBe(true);

    // ARIA & keyboard accessibility on tabs, stat cards, and row expand toggles
    expect(container.querySelector('[role="tablist"]')).not.toBeNull();
    const tabs = container.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    expect(tabs.length).toBe(2);
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(tabs[1].getAttribute("aria-selected")).toBe("false");
    expect(container.querySelectorAll('.stat-card[role="button"][tabindex="0"]').length).toBe(4);
    const expandBtn = container.querySelector<HTMLButtonElement>('button[aria-expanded="false"]');
    expect(expandBtn).not.toBeNull();
    await act(async () => {
      expandBtn!.click();
    });
    expect(container.querySelector('button[aria-expanded="true"]')).not.toBeNull();

    // Changing outbox-only statusFilter must NOT refetch /api/v1/history
    const historyCallsBefore = requestedUrls.filter((u) => u.startsWith("/api/v1/history")).length;
    const statusSel = container.querySelector('select[aria-label="Outbox Status"]') as HTMLSelectElement;
    await act(async () => {
      statusSel.value = "dead_letter";
      statusSel.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    const historyCallsAfter = requestedUrls.filter((u) => u.startsWith("/api/v1/history")).length;
    expect(historyCallsAfter).toBe(historyCallsBefore);
  });
});
