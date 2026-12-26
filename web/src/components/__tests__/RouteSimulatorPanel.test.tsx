// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RouteSimulatorPanel } from "../RouteSimulatorPanel";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

const ADMIN_USER = {
  user_id: "u-admin",
  username: "admin",
  role: "admin" as const,
  memberships: {},
};

const VIEWER_USER = {
  user_id: "u-viewer",
  username: "viewer",
  role: "member" as const,
  memberships: {
    c1: {
      campaign_id: "c1",
      permissions: ["campaign.view"],
      allowed_targets: ["t1"],
      allowed_destinations: ["discord_ops"],
    },
  },
};

const BASE_CATALOG = {
  type_catalog: {
    types: {
      "sensor.reading": {
        plugin_id: "demo",
        sample: {
          event_type: "sensor.reading",
          source_id: "demo",
          target_id: "t1",
          data: { temp: 42 },
        },
      },
    },
  },
};

const BASE_DRAFT = {
  mode: "event_driven",
  enabled: true,
  targets: ["t1"],
  filters: { event_types: ["sensor.*"], has_traits: [] },
  enrichers: ["geo_enricher"],
  formatter: "status_card",
  destinations: ["discord_ops"],
  destination_groups: [],
  campaign_id: "c1",
  post_mode: "update_or_create",
  update_key: "route:{target_id}",
};

describe("RouteSimulatorPanel", () => {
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

  it("loads live and plugin samples, runs dry-run simulation, and renders all 4 stages", async () => {
    const capturedBodies: any[] = [];
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/samples") {
        return jsonResponse({
          samples: {
            "sensor.reading": [
              {
                event_id: "ev-live-1",
                event_type: "sensor.reading",
                source_id: "live",
                target_id: "t1",
                timestamp: "2026-12-26T12:00:00Z",
                data: { temp: 99 },
              },
            ],
          },
        });
      }
      if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
        capturedBodies.push(JSON.parse(String(opts.body)));
        return jsonResponse({
          status: "dry_run",
          route_id: "ops_route",
          route_enabled: true,
          trigger_mode: "event_driven",
          dry_run: true,
          side_effects: false,
          events_in: 1,
          events_matched: 1,
          messages_out: 1,
          duration_ms: 4.2,
          skip_reason: null,
          error: null,
          campaign_gate: {
            campaign_id: "c1",
            campaign_name: "Ops",
            enabled: true,
            passed: true,
            detail: "Campaign 'Ops' is enabled",
          },
          filter_checks: [
            {
              event_id: "ev-live-1",
              event_type: "sensor.reading",
              target_id: "t1",
              matched: true,
              checks: [
                { name: "targets", passed: true, detail: "target_id 't1' is bound to this route" },
                { name: "event_types", passed: true, detail: "event_type 'sensor.reading' matched pattern 'sensor.*'" },
              ],
            },
          ],
          enrichment: {
            steps: [
              {
                event_index: 0,
                event_id: "ev-live-1",
                enricher: "geo_enricher",
                ok: true,
                added_context_keys: ["region"],
                duration_ms: 1.1,
                error: null,
              },
            ],
            enriched_events: [
              {
                event_id: "ev-live-1",
                event_type: "sensor.reading",
                data: { temp: 99 },
                context: { region: "us-east" },
              },
            ],
          },
          formatting: {
            formatter: "status_card",
            ok: true,
            error: null,
            count: 1,
            previews: [
              {
                message: {
                  title: "Temp Alert 99C",
                  description: "High temp in us-east",
                  post_mode: "update_or_create",
                  update_key: "route:t1",
                },
                html: {
                  title: "Temp Alert 99C",
                  url: "",
                  description: "<p>High temp in us-east</p>",
                  fields: [],
                  media: [],
                  tags: ["ops"],
                  footer: "ED-Bridge",
                },
                plain: "Temp Alert 99C\n\nHigh temp in us-east",
              },
            ],
          },
          destinations: {
            resolved: [
              {
                destination_id: "discord_ops",
                plugin: "discord.webhook",
                configured: true,
                enabled: true,
                sink_registered: true,
                would_send: true,
                skip_reason: null,
                fit_ok: true,
                warnings: ["Body approaches recommended length"],
                errors: [],
                adaptations: [],
                planned_messages: [
                  {
                    index: 0,
                    title: "Temp Alert 99C",
                    post_mode: "update_or_create",
                    update_key: "route:t1",
                  },
                ],
              },
            ],
            missing_groups: [],
            total_would_send: 1,
          },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={BASE_DRAFT}
          savedRoute={BASE_DRAFT}
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={notify}
        />,
      );
    });

    expect(container.textContent).toContain("Dry-Run Only • No Messages Sent");
    const optgroups = Array.from(container.querySelectorAll("optgroup")).map((g) => g.label);
    expect(optgroups).toContain("Live Captured Events (1)");
    expect(optgroups).toContain("Plugin Samples (1)");

    // Select the live captured event from the picker
    const sampleSelect = container.querySelector(
      'select[aria-label="Load Input Event"]',
    ) as HTMLSelectElement;
    const liveOption = Array.from(sampleSelect.options).find((o) =>
      o.value.startsWith("live:"),
    )!;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
      setter?.call(sampleSelect, liveOption.value);
      sampleSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    expect(capturedBodies.length).toBe(1);
    expect(capturedBodies[0].route_id).toBe("ops_route");
    expect(capturedBodies[0].events[0].data.temp).toBe(99);
    expect(container.textContent).toContain("Matched");
    expect(container.textContent).toContain("geo_enricher");
    expect(container.textContent).toContain("Temp Alert 99C");
    expect(container.textContent).toContain("Would Send (1)");
    expect(container.textContent).toContain("route:t1");
    expect(container.textContent).toContain("Body approaches recommended length");

    // Switch preview tabs: Plain Text & Raw Outbound JSON
    const plainBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.trim() === "Plain Text",
    )!;
    await act(async () => {
      plainBtn.click();
    });
    expect(container.querySelector("pre")?.textContent).toContain("High temp in us-east");

    const jsonBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.trim() === "Raw Outbound JSON",
    )!;
    await act(async () => {
      jsonBtn.click();
    });
    expect(container.querySelector("pre")?.textContent).toContain('"update_key": "route:t1"');
  });

  it("displays filter failure diagnostics when event is skipped", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
      if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
        return jsonResponse({
          status: "skipped",
          route_id: "ops_route",
          route_enabled: true,
          trigger_mode: "event_driven",
          dry_run: true,
          side_effects: false,
          events_in: 1,
          events_matched: 0,
          messages_out: 0,
          duration_ms: 0.9,
          skip_reason: "No input events matched the route filters",
          error: null,
          campaign_gate: { passed: true, detail: "No campaign gate (global route)" },
          filter_checks: [
            {
              event_id: "ev-1",
              event_type: "sensor.reading",
              target_id: "t_wrong",
              matched: false,
              checks: [
                {
                  name: "targets",
                  passed: false,
                  detail: "target_id='t_wrong' not in route targets ['t1']",
                },
              ],
            },
          ],
          enrichment: { steps: [], enriched_events: [] },
          formatting: { formatter: "status_card", ok: true, error: null, count: 0, previews: [] },
          destinations: { resolved: [], missing_groups: [], total_would_send: 0 },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={BASE_DRAFT}
          savedRoute={BASE_DRAFT}
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });

    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    expect(container.textContent).toContain("Filtered Out");
    expect(container.textContent).toContain("target_id='t_wrong' not in route targets ['t1']");
  });

  it("preloads bridged event from Raw Event Inspector and respects viewer saved-route default", async () => {
    const capturedBodies: any[] = [];
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/samples") {
        return jsonResponse({ error: "Forbidden" }, 403);
      }
      if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
        capturedBodies.push(JSON.parse(String(opts.body)));
        return jsonResponse({
          status: "dry_run",
          route_id: "ops_route",
          route_enabled: true,
          trigger_mode: "event_driven",
          dry_run: true,
          side_effects: false,
          events_in: 1,
          events_matched: 1,
          messages_out: 1,
          duration_ms: 1.5,
          skip_reason: null,
          error: null,
          campaign_gate: { passed: true, detail: "Enabled" },
          filter_checks: [],
          enrichment: { steps: [], enriched_events: [] },
          formatting: { formatter: "status_card", ok: true, error: null, count: 0, previews: [] },
          destinations: { resolved: [], missing_groups: [], total_would_send: 0 },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onConsumeSimEvent = vi.fn();

    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={BASE_DRAFT}
          savedRoute={BASE_DRAFT}
          catalog={BASE_CATALOG}
          user={VIEWER_USER}
          notify={notify}
          initialSimEvent={{
            label: "Live: sensor.reading (2026-12-26)",
            event: {
              event_type: "sensor.reading",
              source_id: "inspector",
              target_id: "t1",
              data: { temp: 777 },
            },
          }}
          onConsumeSimEvent={onConsumeSimEvent}
        />,
      );
    });

    // 403 on /api/v1/samples must not trigger an error toast
    expect(notify).not.toHaveBeenCalled();
    expect(onConsumeSimEvent).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("Loaded event from Raw Event Inspector");
    expect(container.textContent).toContain("Live: sensor.reading (2026-12-26)");

    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    // Viewer defaults to saved route (no `route` override sent) and sends the preloaded event
    expect(capturedBodies.length).toBe(1);
    expect(capturedBodies[0].route).toBeUndefined();
    expect(capturedBodies[0].events[0].data.temp).toBe(777);
  });
});
