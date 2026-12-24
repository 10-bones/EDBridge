// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PostInstallSetupPanel } from "../PostInstallSetupPanel";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value",
  )?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("PostInstallSetupPanel", () => {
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

  it("loads setup context, applies credentials & recipes, clears secrets, and renders companion config", async () => {
    const initialContext = {
      packs: [
        {
          pack_id: "pack_alpha",
          name: "Alpha Pack",
          version: "1.0.0",
          api_version: "1.0",
          description: "",
          author: "",
          license: "MIT",
          homepage: "",
          tags: [],
          source: "directory",
          tree_sha256: "",
          signature_status: "publisher_signed",
          signature_detail: "",
          plugins: [],
          studio_tabs: [],
          studio_editors: [],
          companions: [],
          artifacts: [],
          event_schemas: {},
          recipes: [],
          overrides: { priority: 100, branding: {}, vocabulary: {} },
        },
      ],
      setup_fields: [
        {
          plugin_id: "alpha_plugin",
          plugin_name: "Alpha Plugin",
          source: "pack",
          pack_id: "pack_alpha",
          already_configured: false,
          key: "operator_handle",
          label: "Operator Handle (optional)",
          secret: false,
          placeholder: "e.g. ops-lead",
        },
        {
          plugin_id: "discord",
          plugin_name: "Discord",
          source: "core",
          pack_id: "",
          already_configured: false,
          key: "discord_webhook",
          label: "Discord Webhook URL (optional)",
          secret: true,
          placeholder: "https://discord.com/api/webhooks/...",
        },
      ],
      recipes: [
        {
          pack_id: "pack_alpha",
          pack_name: "Alpha Pack",
          recipe_id: "alpha_status",
          name: "Alpha Status Card",
          description: "Progress summary",
          templates: ["alpha_status"],
          routes: ["alpha_route"],
          targets: [],
          conflicts: { templates: [], routes: [], targets: [] },
          already_imported: false,
          needs_destination: true,
        },
      ],
      companions: [
        {
          pack_id: "pack_alpha",
          pack_name: "Alpha Pack",
          ingest_ready: false,
          companion_id: "alpha_relay",
          name: "Alpha Client Relay",
          description: "Client event relay",
          target_host: "Python 3.11+",
          target_host_versions: ">=3.11",
          platforms: ["windows", "linux"],
          source_dir: "data/companions/alpha_relay",
          package_format: "zip",
          ingestor_target_type: "alpha_plugin.relay",
          protocol: "cloudevents",
          install_steps: ["Extract AlphaRelay.zip into your client plugins folder."],
          download_url: "",
          config_url: "",
          filename: "AlphaRelay.zip",
          sha256: "b".repeat(64),
        },
      ],
      post_setup_hints: ["Copy ingest token into your client relay settings."],
      existing_destinations: [],
      existing_targets: [],
      existing_templates: [],
      existing_routes: [],
    };

    const updatedContext = {
      ...initialContext,
      setup_fields: initialContext.setup_fields.map((f) => ({
        ...f,
        already_configured: true,
      })),
      recipes: initialContext.recipes.map((r) => ({ ...r, already_imported: true })),
      companions: initialContext.companions.map((c) => ({ ...c, ingest_ready: true })),
      existing_destinations: ["discord_main"],
      existing_targets: ["my_relay"],
    };

    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url.startsWith("/api/v1/setup/pack-context")) {
        return jsonResponse(initialContext);
      }
      if (url === "/api/v1/setup/apply" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          env_keys_updated: ["DISCORD_WEBHOOK_URL", "ALPHA_HANDLE", "EDBRIDGE_INGEST_TOKEN"],
          destinations_updated: ["discord_main"],
          targets_updated: ["my_relay"],
          recipes_applied: [
            {
              pack_id: "pack_alpha",
              recipe_id: "alpha_status",
              templates: ["alpha_status"],
              targets: [],
              routes: ["alpha_route"],
            },
          ],
          recipes_skipped: [],
          effective_destination_id: "discord_main",
          context: updatedContext,
        });
      }
      if (
        url === "/api/v1/packs/pack_alpha/companions/alpha_relay/config" &&
        opts?.method === "POST"
      ) {
        return jsonResponse({
          ok: true,
          filename: "alpha_relay_config.json",
          content: '{"ingest_token":"tok_123"}',
          has_token: true,
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onApplied = vi.fn();

    await act(async () => {
      root.render(
        <PostInstallSetupPanel
          packIds={["pack_alpha"]}
          notify={notify}
          onApplied={onApplied}
        />,
      );
    });

    expect(container.textContent).toContain("Guided Quick Setup — Alpha Pack");
    expect(container.textContent).toContain("Alpha Status Card");

    // Enter Operator Handle + Discord Webhook URL
    const handleInput = container.querySelector<HTMLInputElement>(
      "#quick-setup-field-operator_handle",
    )!;
    const webhookInput = container.querySelector<HTMLInputElement>(
      "#quick-setup-field-discord_webhook",
    )!;
    await act(async () => {
      setInputValue(handleInput, "ops-lead");
      setInputValue(webhookInput, "https://discord.com/api/webhooks/1/secret");
    });

    // Destination select auto-indicates discord_main will be created
    const destSelect = container.querySelector<HTMLSelectElement>(
      "#quick-setup-destination-select",
    )!;
    expect(destSelect.textContent).toContain("discord_main — will be created");

    // Submit Quick Setup
    const applyBtn = container.querySelector<HTMLButtonElement>("#quick-setup-apply-btn")!;
    expect(applyBtn.disabled).toBe(false);
    await act(async () => {
      applyBtn.click();
    });

    const applyCall = fetchMock.mock.calls.find(([u]) => u === "/api/v1/setup/apply");
    expect(applyCall).toBeDefined();
    expect(JSON.parse(String(applyCall![1]?.body))).toEqual({
      answers: {
        operator_handle: "ops-lead",
        discord_webhook: "https://discord.com/api/webhooks/1/secret",
      },
      pack_ids: ["pack_alpha"],
      recipes: [
        {
          pack_id: "pack_alpha",
          recipe_id: "alpha_status",
          overwrite: false,
        },
      ],
    });

    // Secret field cleared from input after save
    expect(webhookInput.value).toBe("");
    expect(container.textContent).toContain("Quick Setup Applied");
    expect(container.textContent).toContain("Ingest Token Ready");
    expect(container.textContent).toContain("Copy ingest token into your client relay settings.");
    expect(onApplied).toHaveBeenCalledTimes(1);

    // Open Personal Config preview
    const cfgBtn = container.querySelector<HTMLButtonElement>(
      "#quick-setup-companion-cfg-alpha_relay",
    )!;
    await act(async () => {
      cfgBtn.click();
    });
    expect(container.textContent).toContain("alpha_relay_config.json");
    expect(container.textContent).toContain("tok_123");
  });
});
