// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PackOnboardingView } from "../PackOnboardingView";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

describe("PackOnboardingView", () => {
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

  it("loads catalog, enforces explicit opt-in key trust, and installs selected packs", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          packs: [],
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          official_publisher_key: {
            publisher: "ED-Bridge Official",
            key_id: "ed25519:69396da87dc35bc0",
            trusted: false,
          },
        });
      }
      if (url === "/api/v1/packs/catalog" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          catalog_url: "https://example.org/pack-index.json",
          resolved_url: "https://example.org/pack-index.json",
          api_version: "1.0",
          catalog_name: "Official Catalog",
          description: "Verified packs",
          maintainer: "ED-Bridge Official",
          homepage: "",
          updated_at: "2026-12-23T00:00:00Z",
          public_key_url: "",
          signature_status: "untrusted_key",
          signature_detail: "Signed by unpinned key",
          packs: [
            {
              pack_id: "pack_alpha",
              name: "Alpha Pack",
              version: "1.0.0",
              description: "Alpha domain workflows",
              author: "Core Team",
              license: "MIT",
              min_core_version: "0.1.0",
              homepage: "",
              tags: ["alpha"],
              download_url: "https://example.org/pack_alpha.ebpack",
              sha256: "a".repeat(64),
              publisher: "ED-Bridge Official",
              key_id: "ed25519:69396da87dc35bc0",
              plugins: ["alpha_plugin"],
              companions: ["alpha_client"],
              publisher_trusted: false,
              already_installed: false,
            },
          ],
        });
      }
      if (url === "/api/v1/packs/install-batch" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          installed_count: 1,
          failed_count: 0,
          trusted_official_key: true,
          trusted_official_key_added: true,
          results: [
            {
              ok: true,
              pack_id: "pack_alpha",
              version: "1.0.0",
              signature_status: "publisher_signed",
              source_url: "https://example.org/pack_alpha.ebpack",
            },
          ],
          packs: [],
          packs_onboarding_dismissed: false,
          packs_onboarding_needed: false,
        });
      }
      if (url.startsWith("/api/v1/setup/pack-context")) {
        return jsonResponse({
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
          recipes: [],
          companions: [],
          post_setup_hints: [],
          existing_destinations: [],
          existing_targets: [],
          existing_templates: [],
          existing_routes: [],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onComplete = vi.fn();

    await act(async () => {
      root.render(<PackOnboardingView notify={notify} onComplete={onComplete} />);
    });

    expect(container.textContent).toContain("Welcome — Choose Your Bridge Packs");
    expect(container.textContent).toContain("Alpha Pack");

    // Opt-in checkbox starts unchecked (zero implicit trust)
    const trustBox = container.querySelector<HTMLInputElement>("#onboarding-trust-official-checkbox");
    expect(trustBox).not.toBeNull();
    expect(trustBox!.checked).toBe(false);

    // Select Alpha Pack + explicitly opt in to official key
    const checkboxes = Array.from(container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]'));
    expect(checkboxes.length).toBe(2);
    await act(async () => {
      trustBox!.click();
      checkboxes[1].click();
    });

    const installBtn = container.querySelector<HTMLButtonElement>("#onboarding-install-selected-btn")!;
    expect(installBtn.disabled).toBe(false);
    await act(async () => {
      installBtn.click();
    });

    const batchCall = fetchMock.mock.calls.find(([u]) => u === "/api/v1/packs/install-batch");
    expect(batchCall).toBeDefined();
    expect(JSON.parse(String(batchCall![1]?.body))).toEqual({
      trust_official_key: true,
      overwrite: true,
      items: [
        {
          url: "https://example.org/pack_alpha.ebpack",
          sha256: "a".repeat(64),
          pack_id: "pack_alpha",
        },
      ],
    });
    expect(container.textContent).toContain("Installation Complete (1 installed)");
    expect(container.textContent).toContain("Guided Quick Setup — Alpha Pack");
  });

  it("handles offline catalog error gracefully and allows skipping to Core only", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          packs: [],
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          official_publisher_key: {
            publisher: "ED-Bridge Official",
            key_id: "ed25519:69396da87dc35bc0",
            trusted: false,
          },
        });
      }
      if (url === "/api/v1/packs/catalog") {
        return jsonResponse({ error: "Network unreachable" }, 400);
      }
      if (url === "/api/v1/packs/onboarding/dismiss" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          packs_onboarding_dismissed: true,
          packs_onboarding_needed: false,
        });
      }
      if (url.startsWith("/api/v1/setup/pack-context")) {
        return jsonResponse({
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
          recipes: [],
          companions: [],
          post_setup_hints: [],
          existing_destinations: [],
          existing_targets: [],
          existing_templates: [],
          existing_routes: [],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onComplete = vi.fn();

    await act(async () => {
      root.render(<PackOnboardingView notify={notify} onComplete={onComplete} />);
    });

    expect(container.textContent).toContain("Catalog unavailable offline or blocked by network policy");
    expect(container.textContent).toContain("Network unreachable");

    const skipBtn = container.querySelector<HTMLButtonElement>("#onboarding-skip-btn")!;
    await act(async () => {
      skipBtn.click();
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/packs/onboarding/dismiss",
      expect.objectContaining({ method: "POST" }),
    );
    expect(onComplete).toHaveBeenCalledWith("dashboard");
  });

  it("offers retry and Skip — Use Core Only instead of trapping when batch install fails", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          packs: [],
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          official_publisher_key: {
            publisher: "ED-Bridge Official",
            key_id: "ed25519:69396da87dc35bc0",
            trusted: false,
          },
        });
      }
      if (url === "/api/v1/packs/catalog" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          catalog_url: "https://example.org/pack-index.json",
          resolved_url: "https://example.org/pack-index.json",
          api_version: "1.0",
          catalog_name: "Official Catalog",
          description: "",
          maintainer: "",
          homepage: "",
          updated_at: "",
          public_key_url: "",
          signature_status: "untrusted_key",
          signature_detail: "Unpinned key",
          packs: [
            {
              pack_id: "pack_alpha",
              name: "Alpha Pack",
              version: "1.0.0",
              description: "",
              author: "",
              license: "MIT",
              min_core_version: "0.1.0",
              homepage: "",
              tags: [],
              download_url: "https://example.org/pack_alpha.ebpack",
              sha256: "a".repeat(64),
              publisher: "ED-Bridge Official",
              key_id: "ed25519:69396da87dc35bc0",
              plugins: ["alpha_plugin"],
              companions: [],
              publisher_trusted: false,
              already_installed: false,
            },
          ],
        });
      }
      if (url === "/api/v1/packs/install-batch" && opts?.method === "POST") {
        return jsonResponse({
          ok: false,
          installed_count: 0,
          failed_count: 1,
          trusted_official_key: false,
          trusted_official_key_added: false,
          results: [
            {
              ok: false,
              pack_id: "pack_alpha",
              source_url: "https://example.org/pack_alpha.ebpack",
              error: "Untrusted publisher key in strict mode",
            },
          ],
          packs: [],
          packs_onboarding_dismissed: false,
          packs_onboarding_needed: true,
        });
      }
      if (url === "/api/v1/packs/onboarding/dismiss" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          packs_onboarding_dismissed: true,
          packs_onboarding_needed: false,
        });
      }
      if (url.startsWith("/api/v1/setup/pack-context")) {
        return jsonResponse({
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
          recipes: [],
          companions: [],
          post_setup_hints: [],
          existing_destinations: [],
          existing_targets: [],
          existing_templates: [],
          existing_routes: [],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onComplete = vi.fn();

    await act(async () => {
      root.render(<PackOnboardingView notify={notify} onComplete={onComplete} />);
    });

    const checkboxes = Array.from(container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]'));
    await act(async () => {
      checkboxes[1].click();
    });
    const installBtn = container.querySelector<HTMLButtonElement>("#onboarding-install-selected-btn")!;
    await act(async () => {
      installBtn.click();
    });

    expect(container.textContent).toContain("Installation Complete (0 installed, 1 failed)");
    expect(container.textContent).toContain("Back to Pack Selection");
    expect(container.textContent).toContain("Skip — Use Core Only");
    expect(container.textContent).not.toContain("Continue to Dashboard");
  });
});
