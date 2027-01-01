// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PacksPanel } from "../PacksPanel";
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

const MEMBER_USER: AuthUser = {
  user_id: "u-member",
  username: "member",
  role: "member",
};

const SAMPLE_PACKS_RESPONSE = {
  packs: [
    {
      pack_id: "edbridge-elite",
      name: "Elite Dangerous Pack",
      version: "2.1.0",
      api_version: "1.0",
      description: "Official Elite Dangerous pack",
      author: "ED-Bridge",
      license: "MIT",
      homepage: "",
      tags: ["elite"],
      source: "entrypoint",
      tree_sha256: "a".repeat(64),
      signature_status: "publisher_signed",
      signature_detail: "Signed by ED-Bridge Official",
      plugins: [{ plugin_id: "elite_dangerous", isolation: "in_process", enabled_by_default: true }],
      studio_tabs: [],
      studio_editors: [],
      companions: [],
      artifacts: [],
      event_schemas: {},
      recipes: [],
      overrides: { priority: 10, branding: {}, vocabulary: {} },
    },
  ],
  pack_catalog_urls: ["https://example.org/pack-index.json"],
  official_publisher_key: {
    publisher: "ED-Bridge Official",
    key_id: "ed25519:69396da87dc35bc0",
    trusted: false,
  },
};

describe("PacksPanel admin installer & catalog browse", () => {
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

  it("hides admin installer for non-admins and renders signed catalog entries for admins", async () => {
    let officialTrusted = false;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          ...SAMPLE_PACKS_RESPONSE,
          official_publisher_key: {
            ...SAMPLE_PACKS_RESPONSE.official_publisher_key,
            trusted: officialTrusted,
          },
        });
      }
      if (url === "/api/v1/security/trust-official-key" && opts?.method === "POST") {
        officialTrusted = true;
        return jsonResponse(
          {
            ok: true,
            publisher: "ED-Bridge Official",
            key_id: "ed25519:69396da87dc35bc0",
            trusted: true,
          },
          201,
        );
      }
      if (url === "/api/v1/config") return jsonResponse({ config: { destinations: { main: {} } } });
      if (url === "/api/v1/packs/catalog" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          catalog_url: "https://example.org/pack-index.json",
          resolved_url: "https://example.org/pack-index.json",
          api_version: "1.0",
          catalog_name: "Official ED-Bridge Catalog",
          description: "Verified packs",
          maintainer: "ED-Bridge Official",
          homepage: "",
          updated_at: "2026-12-22T00:00:00Z",
          public_key_url: "",
          signature_status: "publisher_signed",
          signature_detail: "Verified Ed25519 signature",
          packs: [
            {
              pack_id: "edbridge-devops",
              name: "DevOps Reference Pack",
              version: "2.1.0",
              description: "Service health monitoring pack",
              author: "ED-Bridge",
              license: "MIT",
              min_core_version: "2.0.0",
              homepage: "",
              tags: ["devops"],
              download_url: "https://example.org/edbridge-devops.ebpack",
              sha256: "b".repeat(64),
              publisher: "ED-Bridge Official",
              key_id: "ed25519:69396da87dc35bc0",
              plugins: ["devops_ops"],
              companions: [],
              publisher_trusted: true,
              already_installed: false,
            },
          ],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    // 1) Non-admin sees installed pack but NO installer card
    await act(async () => {
      root.render(<PacksPanel notify={notify} user={MEMBER_USER} />);
    });
    expect(container.textContent).toContain("Elite Dangerous Pack");
    expect(container.textContent).not.toContain("Install Bridge Pack");
    expect(container.querySelector("#trust-official-key-btn")).toBeNull();

    // 2) Admin sees 3-mode installer, opt-in official key trust button, switches to Browse Catalog
    await act(async () => {
      root.render(<PacksPanel notify={notify} user={ADMIN_USER} />);
    });
    expect(container.textContent).toContain("Install Bridge Pack");
    const trustBtn = container.querySelector<HTMLButtonElement>("#trust-official-key-btn");
    expect(trustBtn).not.toBeNull();
    await act(async () => {
      trustBtn!.click();
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/security/trust-official-key",
      expect.objectContaining({ method: "POST" }),
    );
    expect(container.querySelector("#trust-official-key-btn")).toBeNull();
    expect(container.textContent).toContain("signing key trusted");

    const catalogTabBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Browse Catalog"),
    )!;
    await act(async () => {
      catalogTabBtn.click();
    });

    const fetchBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Fetch Catalog"),
    )!;
    await act(async () => {
      fetchBtn.click();
    });

    const catalogCall = fetchMock.mock.calls.find(([url]) => url === "/api/v1/packs/catalog");
    expect(catalogCall).toBeDefined();
    expect(JSON.parse(String(catalogCall![1]?.body))).toEqual({
      url: "https://example.org/pack-index.json",
    });
    expect(container.textContent).toContain("Official ED-Bridge Catalog");
    expect(container.textContent).toContain("Verified Catalog");
    expect(container.textContent).toContain("DevOps Reference Pack");
  });

  it("displays Core + Pack update banners from cached status and manual Check Updates", async () => {
    let checked = false;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          ...SAMPLE_PACKS_RESPONSE,
          packs: [
            {
              ...SAMPLE_PACKS_RESPONSE.packs[0],
              pack_id: "demo_pack",
              name: "Demo Pack",
              version: "1.0.0",
              source: "directory",
            },
          ],
        });
      }
      if (url === "/api/v1/config") return jsonResponse({ config: { destinations: {} } });
      if (url === "/api/v1/updates/status") {
        return jsonResponse({
          ok: true,
          enabled: false,
          interval_hours: 24,
          core_release_check_url: "https://api.github.com/repos/10-bones/EDBridge/releases/latest",
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          last_checked_at: checked ? "2026-12-24T00:00:00Z" : null,
          source: checked ? "manual" : "none",
          core: {
            current_version: "3.0.0",
            latest_version: checked ? "3.1.0" : null,
            tag_name: checked ? "v3.1.0" : "",
            update_available: checked,
            release_url: checked ? "https://github.com/10-bones/EDBridge/releases/tag/v3.1.0" : "",
            release_name: checked ? "ED-Bridge v3.1.0" : "",
            published_at: "",
            checked_url: "",
            error: null,
          },
          packs: [],
          core_update_available: checked,
          pack_updates_available: 0,
          total_updates_available: checked ? 1 : 0,
          warnings: [],
        });
      }
      if (url === "/api/v1/updates/check" && opts?.method === "POST") {
        checked = true;
        return jsonResponse({
          ok: true,
          enabled: false,
          interval_hours: 24,
          core_release_check_url: "https://api.github.com/repos/10-bones/EDBridge/releases/latest",
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          last_checked_at: "2026-12-24T00:00:00Z",
          source: "manual",
          core: {
            current_version: "3.0.0",
            latest_version: "3.1.0",
            tag_name: "v3.1.0",
            update_available: true,
            release_url: "https://github.com/10-bones/EDBridge/releases/tag/v3.1.0",
            release_name: "ED-Bridge v3.1.0",
            published_at: "2026-12-24T00:00:00Z",
            checked_url: "https://api.github.com/repos/10-bones/EDBridge/releases/latest",
            error: null,
          },
          packs: [
            {
              pack_id: "demo_pack",
              name: "Demo Pack",
              installed_version: "1.0.0",
              latest_version: "2.0.0",
              update_available: true,
              source: "directory",
              can_auto_update: true,
              download_url: "https://example.org/demo_pack-2.0.0.ebpack",
              sha256: "c".repeat(64),
              catalog_url: "https://example.org/pack-index.json",
              catalog_signature_status: "publisher_signed",
              publisher_trusted: true,
            },
          ],
          core_update_available: true,
          pack_updates_available: 1,
          total_updates_available: 2,
          warnings: [],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onUpdatesChanged = vi.fn();

    await act(async () => {
      root.render(
        <PacksPanel
          notify={notify}
          user={ADMIN_USER}
          onUpdatesChanged={onUpdatesChanged}
        />,
      );
    });

    expect(container.textContent).toContain("Off (opt-in)");
    const checkBtn = container.querySelector<HTMLButtonElement>("#check-pack-updates-btn");
    expect(checkBtn).not.toBeNull();
    await act(async () => {
      checkBtn!.click();
    });

    expect(onUpdatesChanged).toHaveBeenCalledTimes(1);
    expect(container.querySelector("#core-update-banner")).not.toBeNull();
    expect(container.textContent).toContain("v3.0.0 → v3.1.0");
    expect(container.textContent).toContain("Updates Available (1)");
    expect(container.textContent).toContain("v1.0.0 → v2.0.0");
    expect(container.textContent).toContain("Update to v2.0.0");
  });

  it("shows min_core_version incompatibility badge and 1-click rollback button", async () => {
    let currentVersion = "2.0.0";
    let rollbackVersion: string | null = "1.0.0";
    vi.spyOn(window, "confirm").mockReturnValue(true);

    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") {
        return jsonResponse({
          ...SAMPLE_PACKS_RESPONSE,
          packs: [
            {
              ...SAMPLE_PACKS_RESPONSE.packs[0],
              pack_id: "demo_pack",
              name: "Demo Pack",
              version: currentVersion,
              source: "directory",
              rollback_available: Boolean(rollbackVersion),
              rollback_version: rollbackVersion,
            },
          ],
        });
      }
      if (url === "/api/v1/packs/demo_pack/rollback" && opts?.method === "POST") {
        currentVersion = "1.0.0";
        rollbackVersion = "2.0.0";
        return jsonResponse({
          ok: true,
          pack_id: "demo_pack",
          version: "1.0.0",
          rolled_back_from: "2.0.0",
          rolled_back_to: "1.0.0",
        });
      }
      if (url === "/api/v1/config") return jsonResponse({ config: { destinations: {} } });
      if (url === "/api/v1/updates/status") {
        return jsonResponse({
          ok: true,
          enabled: false,
          interval_hours: 24,
          core_release_check_url: "",
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          last_checked_at: "2026-12-24T00:00:00Z",
          source: "manual",
          core: {
            current_version: "3.1.0",
            latest_version: "3.1.0",
            tag_name: "v3.1.0",
            update_available: false,
            release_url: "",
            release_name: "",
            published_at: "",
            checked_url: "",
            error: null,
          },
          packs: [
            {
              pack_id: "demo_pack",
              name: "Demo Pack",
              installed_version: currentVersion,
              latest_version: "3.0.0",
              min_core_version: "99.0.0",
              core_compatible: false,
              update_available: true,
              source: "directory",
              can_auto_update: false,
              download_url: "https://example.org/demo_pack-3.0.0.ebpack",
              sha256: "d".repeat(64),
              catalog_url: "https://example.org/pack-index.json",
              catalog_signature_status: "publisher_signed",
              publisher_trusted: true,
            },
          ],
          core_update_available: false,
          pack_updates_available: 1,
          total_updates_available: 1,
          warnings: [],
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<PacksPanel notify={notify} user={ADMIN_USER} />);
    });

    // Incompatible update shows Requires Core badge instead of Update button
    expect(container.textContent).toContain("Requires Core >= v99.0.0");
    expect(container.textContent).not.toContain("Update to v3.0.0");

    // 1-click Rollback button is rendered and invokes POST /api/v1/packs/demo_pack/rollback
    const rbBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Rollback to v1.0.0"),
    );
    expect(rbBtn).toBeDefined();
    await act(async () => {
      rbBtn!.click();
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/packs/demo_pack/rollback",
      expect.objectContaining({ method: "POST" }),
    );
    expect(notify).toHaveBeenCalledWith(expect.stringContaining("Rolled back 'demo_pack'"));
    expect(container.textContent).toContain("Rollback to v2.0.0");
  });

  it("surfaces inline catalog fetch error with Retry and strips non-http release_url", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/packs") return jsonResponse(SAMPLE_PACKS_RESPONSE);
      if (url === "/api/v1/config") return jsonResponse({ config: { destinations: {} } });
      if (url === "/api/v1/updates/status") {
        return jsonResponse({
          ok: true,
          enabled: false,
          interval_hours: 24,
          core_release_check_url: "",
          pack_catalog_urls: ["https://example.org/pack-index.json"],
          last_checked_at: null,
          source: "manual",
          core: {
            current_version: "3.5.0",
            latest_version: "3.5.1",
            tag_name: "v3.5.1",
            update_available: true,
            release_url: "javascript:alert(1)",
            release_name: "Bad",
            published_at: "",
            checked_url: "",
            error: null,
          },
          packs: [],
          core_update_available: true,
          pack_updates_available: 0,
          total_updates_available: 1,
          warnings: [],
        });
      }
      if (url === "/api/v1/packs/catalog" && opts?.method === "POST") {
        return jsonResponse({ error: "Catalog upstream unreachable" }, 502);
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<PacksPanel notify={vi.fn()} user={ADMIN_USER} initialTab="catalog" />);
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });

    // Unsafe javascript: release_url is suppressed
    expect(container.querySelector("#core-update-banner")).not.toBeNull();
    expect(container.querySelector("#core-update-banner a")).toBeNull();

    // Silent catalog auto-fetch failure renders inline warn-box alert with Retry button
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("Catalog upstream unreachable");
    expect(alert?.textContent).toContain("Retry");
  });
});
