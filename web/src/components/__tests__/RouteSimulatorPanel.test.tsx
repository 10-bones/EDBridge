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
    types: [
      {
        type_id: "sensor.reading",
        plugin_id: "demo",
        sample: {
          event_type: "sensor.reading",
          source_id: "demo",
          target_id: "t1",
          data: { temp: 42 },
        },
      },
    ],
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
    // Plugin samples must use type_id from array entries, never numeric array indices ("0")
    const pluginOption = Array.from(sampleSelect.options).find((o) =>
      o.value.startsWith("plugin:"),
    )!;
    expect(pluginOption.textContent).toBe("sensor.reading (demo)");
    expect(pluginOption.textContent).not.toContain("0 (demo)");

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
    expect(capturedBodies[0].run_enrichers).toBe(false);
    expect(capturedBodies[0].events[0].data.temp).toBe(777);
  });

  it("blocks external preview media until opted in, handles fit_ok=null and coalescing, and clears stale state on switch/error", async () => {
    let resolveDeferred: ((resp: Response) => void) | null = null;
    let callCount = 0;
    const capturedBodies: any[] = [];
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
      if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
        callCount += 1;
        capturedBodies.push(JSON.parse(String(opts.body)));
        if (callCount === 1) {
          return jsonResponse({
            status: "dry_run",
            route_id: "ops_route",
            route_enabled: true,
            trigger_mode: "event_driven",
            dry_run: true,
            side_effects: true,
            live_enrichers_ran: true,
            events_in: 2,
            events_matched: 2,
            messages_out: 2,
            duration_ms: 2.1,
            skip_reason: null,
            error: null,
            campaign_gate: { passed: true, detail: "Enabled" },
            filter_checks: [],
            enrichment: { steps: [], enriched_events: [] },
            formatting: {
              formatter: "status_card",
              ok: true,
              error: null,
              count: 1,
              previews: [
                {
                  message: { title: "Media Card", description: "Has media" },
                  html: {
                    title: "Media Card",
                    url: "",
                    description:
                      '<p>Hello <img src="https://tracker.invalid/pixel.png" alt="px"></p>',
                    fields: [],
                    media: [
                      {
                        url: "https://tracker.invalid/banner.png",
                        media_type: "image",
                        alt_text: "Banner",
                      },
                    ],
                    tags: [],
                    footer: "",
                  },
                  plain: "Media Card",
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
                  fit_ok: null,
                  warnings: [],
                  errors: [],
                  adaptations: [],
                  planned_intents: 2,
                  coalesced_deliveries: 1,
                  coalesced_count: 1,
                  planned_messages: [],
                },
              ],
              missing_groups: [],
              total_planned_intents: 2,
              total_would_send: 1,
            },
          });
        }
        if (callCount === 2) {
          return jsonResponse({ error: "Forbidden" }, 403);
        }
        return await new Promise<Response>((resolve) => {
          resolveDeferred = resolve;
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
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });

    // Opt in to live enrichers checkbox
    const liveCheckbox = container.querySelector(
      'input[aria-label="Run live enrichers"]',
    ) as HTMLInputElement;
    expect(liveCheckbox.checked).toBe(false);
    await act(async () => {
      liveCheckbox.click();
    });
    expect(liveCheckbox.checked).toBe(true);

    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    expect(capturedBodies[0].run_enrichers).toBe(true);
    // Unsolicited external images must NOT be rendered by default
    expect(container.querySelectorAll("img").length).toBe(0);
    expect(container.textContent).toContain("Load External Media");
    expect(container.textContent).toContain("Not evaluated");
    expect(container.textContent).toContain("1 update(s) coalesced in batch");

    // Clicking "Load External Media" enables BOTH inline and attachment preview images
    const loadMediaBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Load External Media"),
    )!;
    await act(async () => {
      loadMediaBtn.click();
    });
    const imgSrcs = Array.from(container.querySelectorAll("img")).map((img) =>
      img.getAttribute("src"),
    );
    expect(imgSrcs).toContain("https://tracker.invalid/pixel.png");
    expect(imgSrcs).toContain("https://tracker.invalid/banner.png");

    // Failed rerun must clear previous green result and reset external media consent
    await act(async () => {
      runBtn.click();
    });
    expect(container.textContent).toContain("Forbidden");
    expect(container.textContent).not.toContain("Media Card");

    // Switching routeId while a request is in flight discards the late response AND resets live opt-in
    await act(async () => {
      runBtn.click();
    });
    expect(resolveDeferred).not.toBeNull();
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="other_route"
          draft={{ ...BASE_DRAFT, campaign_id: "c2" }}
          savedRoute={{ ...BASE_DRAFT, campaign_id: "c2" }}
          activeCampaignId="c2"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });
    const resetCheckbox = container.querySelector(
      'input[aria-label="Run live enrichers"]',
    ) as HTMLInputElement;
    expect(resetCheckbox.checked).toBe(false);
    await act(async () => {
      resolveDeferred!(
        jsonResponse({
          status: "dry_run",
          route_id: "ops_route",
          route_enabled: true,
          trigger_mode: "event_driven",
          dry_run: true,
          side_effects: false,
          events_in: 1,
          events_matched: 1,
          messages_out: 1,
          duration_ms: 1.0,
          skip_reason: null,
          error: null,
          campaign_gate: { passed: true, detail: "OK" },
          filter_checks: [],
          enrichment: { steps: [], enriched_events: [] },
          formatting: {
            formatter: "status_card",
            ok: true,
            error: null,
            count: 1,
            previews: [
              {
                message: { title: "STALE_RESULT" },
                html: {
                  title: "STALE_RESULT",
                  url: "",
                  description: "",
                  fields: [],
                  media: [],
                  tags: [],
                  footer: "",
                },
                plain: "STALE_RESULT",
              },
            ],
          },
          destinations: { resolved: [], missing_groups: [], total_would_send: 0 },
        }),
      );
    });
    expect(container.textContent).not.toContain("STALE_RESULT");
  });

  it("disables Run button for viewer on unsaved draft with no savedRoute", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ samples: {} })),
    );

    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="unsaved_new"
          draft={{ ...BASE_DRAFT, campaign_id: "c1" }}
          savedRoute={null}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={VIEWER_USER}
          notify={vi.fn()}
        />,
      );
    });

    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    ) as HTMLButtonElement;
    expect(runBtn.disabled).toBe(true);
  });

  it("invalidates in-flight first simulation on JSON edit, clears stale results on draft edit, and resets state on user switch", async () => {
    let resolveFirst: ((resp: Response) => void) | null = null;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
      if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
        if (!resolveFirst) {
          return await new Promise<Response>((resolve) => {
            resolveFirst = resolve;
          });
        }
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
          duration_ms: 1.0,
          skip_reason: null,
          error: null,
          campaign_gate: { passed: true, detail: "OK" },
          filter_checks: [],
          enrichment: { steps: [], enriched_events: [] },
          formatting: {
            formatter: "status_card",
            ok: true,
            error: null,
            count: 1,
            previews: [
              {
                message: { title: "FRESH_CARD" },
                html: {
                  title: "FRESH_CARD",
                  url: "",
                  description: "",
                  fields: [],
                  media: [],
                  tags: [],
                  footer: "",
                },
                plain: "FRESH_CARD",
              },
            ],
          },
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
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });

    // 1. Start the VERY FIRST simulation (result is still null) and edit JSON mid-flight
    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });
    expect(resolveFirst).not.toBeNull();

    const textarea = container.querySelector(
      'textarea[aria-label="Input Event Payload"]',
    ) as HTMLTextAreaElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      setter?.call(textarea, '{"event_type":"sensor.reading","data":{"temp":100}}');
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      textarea.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      resolveFirst!(
        jsonResponse({
          status: "dry_run",
          route_id: "ops_route",
          route_enabled: true,
          trigger_mode: "event_driven",
          dry_run: true,
          side_effects: false,
          events_in: 1,
          events_matched: 1,
          messages_out: 1,
          duration_ms: 1.0,
          skip_reason: null,
          error: null,
          campaign_gate: { passed: true, detail: "OK" },
          filter_checks: [],
          enrichment: { steps: [], enriched_events: [] },
          formatting: {
            formatter: "status_card",
            ok: true,
            error: null,
            count: 1,
            previews: [
              {
                message: { title: "STALE_FIRST_RUN" },
                html: {
                  title: "STALE_FIRST_RUN",
                  url: "",
                  description: "",
                  fields: [],
                  media: [],
                  tags: [],
                  footer: "",
                },
                plain: "STALE_FIRST_RUN",
              },
            ],
          },
          destinations: { resolved: [], missing_groups: [], total_would_send: 0 },
        }),
      );
    });
    expect(container.textContent).not.toContain("STALE_FIRST_RUN");

    // 2. Run second simulation, then edit same-ID draft formatter -> clears stale result
    await act(async () => {
      runBtn.click();
    });
    expect(container.textContent).toContain("FRESH_CARD");
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={{ ...BASE_DRAFT, formatter: "other_card" }}
          savedRoute={BASE_DRAFT}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });
    expect(container.textContent).not.toContain("FRESH_CARD");

    // 3. Switching authenticated user without unmount clears consumed JSON payload
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={BASE_DRAFT}
          savedRoute={BASE_DRAFT}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={VIEWER_USER}
          notify={vi.fn()}
        />,
      );
    });
    expect(textarea.value).not.toContain('"temp":100');
  });

  it("resets live-enricher consent when draft enrichers change on the same route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
        return jsonResponse({});
      }),
    );

    const draftA = { ...BASE_DRAFT, enrichers: ["geo_enricher"] };
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={draftA}
          savedRoute={null}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });

    const liveCb = Array.from(container.querySelectorAll('input[type="checkbox"]')).find((el) =>
      el.closest("label")?.textContent?.includes("Run live enrichers"),
    ) as HTMLInputElement;
    expect(liveCb).toBeTruthy();
    expect(liveCb.checked).toBe(false);

    await act(async () => {
      liveCb.click();
    });
    expect(liveCb.checked).toBe(true);

    // Replace enrichers on the exact same routeId / routeSource / campaign -> consent resets
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={{ ...BASE_DRAFT, enrichers: ["other_live_enricher"] }}
          savedRoute={null}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });
    expect(liveCb.checked).toBe(false);
  });

  it("sends expected_enrichers on saved-route live simulation and shows preview truncation warning", async () => {
    const capturedBodies: any[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, opts?: RequestInit) => {
        if (url === "/api/v1/samples") return jsonResponse({ samples: {} });
        if (url === "/api/v1/routes/simulate" && opts?.method === "POST") {
          capturedBodies.push(JSON.parse(String(opts.body)));
          return jsonResponse({
            status: "dry_run",
            route_id: "ops_route",
            route_enabled: true,
            trigger_mode: "event_driven",
            dry_run: true,
            side_effects: true,
            events_in: 1,
            events_matched: 1,
            messages_out: 205,
            previews_truncated: true,
            previews_limit: 200,
            duration_ms: 2.1,
            skip_reason: null,
            error: null,
            campaign_gate: { passed: true, detail: "Campaign active" },
            filter_checks: [],
            enrichment: { steps: [], enriched_events: [] },
            formatting: {
              formatter: "status_card",
              ok: true,
              error: null,
              count: 205,
              previews_shown: 1,
              truncated: true,
              previews: [
                {
                  message: { title: "Msg 1", description: "Body", fields: [] },
                  plain: "Msg 1",
                  discord: "Msg 1",
                  html: "<p>Msg 1</p>",
                },
              ],
            },
            destinations: { resolved: [], missing_groups: [], total_would_send: 205 },
          });
        }
        return jsonResponse({});
      }),
    );

    const savedWithEnricher = { ...BASE_DRAFT, enrichers: ["geo_enricher"] };
    await act(async () => {
      root.render(
        <RouteSimulatorPanel
          routeId="ops_route"
          draft={savedWithEnricher}
          savedRoute={savedWithEnricher}
          activeCampaignId="c1"
          catalog={BASE_CATALOG}
          user={ADMIN_USER}
          notify={vi.fn()}
        />,
      );
    });

    // Switch to Saved Route source, opt into live enrichers, and run simulation
    const routeSourceSelect = container.querySelector(
      'select[aria-label="Route Definition"]',
    ) as HTMLSelectElement;
    expect(routeSourceSelect).not.toBeNull();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
      setter?.call(routeSourceSelect, "saved");
      routeSourceSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    const liveCb = Array.from(container.querySelectorAll('input[type="checkbox"]')).find((el) =>
      el.closest("label")?.textContent?.includes("Run live enrichers"),
    ) as HTMLInputElement;
    await act(async () => {
      liveCb.click();
    });
    const runBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Run Dry-Run Simulation"),
    )!;
    await act(async () => {
      runBtn.click();
    });

    expect(capturedBodies.length).toBe(1);
    expect(capturedBodies[0].run_enrichers).toBe(true);
    expect(capturedBodies[0].expected_enrichers).toEqual(["geo_enricher"]);
    expect(container.textContent).toContain("Showing first 1 of 205 outbound messages");
  });
});
