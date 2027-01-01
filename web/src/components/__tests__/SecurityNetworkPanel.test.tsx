// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SecurityNetworkPanel } from "../SecurityNetworkPanel";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

function jsonResponse(body: any, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  } as Response;
}

describe("SecurityNetworkPanel official key trust & catalog URLs", () => {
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

  it("pins the official key on click and persists edited pack_catalog_urls", async () => {
    let trusted = false;
    let savedBody: any = null;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/security" && (!opts?.method || opts.method === "GET")) {
        return jsonResponse({
          auth_mode: "local",
          require_tls_for_remote_ingest: true,
          trusted_proxies: [],
          plugin_trust_mode: "warn",
          require_signed_bus: true,
          delivery_retry_enabled: true,
          delivery_retry_max_attempts: 4,
          delivery_retry_backoff_seconds: [30, 120, 600],
          pack_catalog_urls: [
            "https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json",
          ],
          network: {
            allow_private_networks: null,
            block_link_local: true,
            require_https_for_remote: false,
            max_redirects: 5,
            allowed_hosts: [],
            blocked_hosts: [],
          },
          effective_network: { allow_private_networks: true },
          trusted_publishers: trusted
            ? [
                {
                  key_id: "ed25519:69396da87dc35bc0",
                  publisher: "ED-Bridge Official",
                  added_at: "2026-12-23T00:00:00Z",
                },
              ]
            : [],
          official_publisher_key: {
            publisher: "ED-Bridge Official",
            key_id: "ed25519:69396da87dc35bc0",
            trusted,
          },
        });
      }
      if (url === "/api/v1/security/trust-official-key" && opts?.method === "POST") {
        trusted = true;
        return jsonResponse(
          {
            ok: true,
            key_id: "ed25519:69396da87dc35bc0",
            publisher: "ED-Bridge Official",
            trusted: true,
          },
          201,
        );
      }
      if (url === "/api/v1/security" && opts?.method === "PUT") {
        savedBody = JSON.parse(String(opts.body));
        return jsonResponse({ ok: true });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<SecurityNetworkPanel notify={notify} />);
    });

    const trustBtn = container.querySelector<HTMLButtonElement>("#security-trust-official-key-btn");
    expect(trustBtn).not.toBeNull();
    await act(async () => {
      trustBtn!.click();
    });

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/security/trust-official-key",
      expect.objectContaining({ method: "POST" }),
    );
    expect(container.querySelector("#security-trust-official-key-btn")).toBeNull();
    expect(container.textContent).toContain("Official Key Pinned");

    // Clear catalog URLs and save -> sends empty list
    const textarea = container.querySelector<HTMLTextAreaElement>("#pack-catalog-urls-input")!;
    expect(textarea.value).toContain("pack-index.json");
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    await act(async () => {
      setter.call(textarea, "https://custom.example.org/pack-index.json\n");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save Security & Network Settings"),
    )!;
    await act(async () => {
      saveBtn.click();
    });

    expect(savedBody).not.toBeNull();
    expect(savedBody.pack_catalog_urls).toEqual(["https://custom.example.org/pack-index.json"]);
  });

  it("triggers backup zip and diagnostics json downloads", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/security") {
        return jsonResponse({
          auth_mode: "local",
          network: {},
          effective_network: { allow_private_networks: true },
          trusted_publishers: [],
          pack_catalog_urls: [],
        });
      }
      if (url === "/api/v1/backup/export" && opts?.method === "POST") {
        return {
          ok: true,
          status: 200,
          headers: new Headers({
            "Content-Disposition": 'attachment; filename="edbridge-backup-test.zip"',
          }),
          blob: async () => new Blob(["PK\x03\x04"], { type: "application/zip" }),
        } as unknown as Response;
      }
      if (url === "/api/v1/diagnostics/bundle") {
        return {
          ok: true,
          status: 200,
          headers: new Headers({
            "Content-Disposition": 'attachment; filename="edbridge-diagnostics-test.json"',
          }),
          blob: async () => new Blob(['{"ok":true}'], { type: "application/json" }),
        } as unknown as Response;
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const createObjectURL = vi.fn(() => "blob:mock-url");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { ...URL, createObjectURL, revokeObjectURL });
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    const notify = vi.fn();

    await act(async () => {
      root.render(<SecurityNetworkPanel notify={notify} />);
    });

    const bakBtn = container.querySelector<HTMLButtonElement>("#download-backup-btn")!;
    expect(bakBtn).not.toBeNull();
    await act(async () => {
      bakBtn.click();
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/backup/export",
      expect.objectContaining({ method: "POST" }),
    );

    const diagBtn = container.querySelector<HTMLButtonElement>("#download-diagnostics-btn")!;
    expect(diagBtn).not.toBeNull();
    await act(async () => {
      diagBtn.click();
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/diagnostics/bundle",
      expect.objectContaining({ method: "GET" }),
    );
    expect(clickSpy).toHaveBeenCalledTimes(2);
    expect(createObjectURL).toHaveBeenCalledTimes(2);
    expect(revokeObjectURL).toHaveBeenCalledTimes(2);
  });

  it("toggles opt-in background update checks, saves interval/URL, and runs Check Now", async () => {
    let savedBody: any = null;
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/security" && (!opts?.method || opts.method === "GET")) {
        return jsonResponse({
          auth_mode: "local",
          network: {},
          effective_network: { allow_private_networks: true },
          trusted_publishers: [],
          pack_catalog_urls: [],
          update_check_enabled: false,
          update_check_interval_hours: 24,
          core_release_check_url: "https://api.github.com/repos/10-bones/EDBridge/releases/latest",
        });
      }
      if (url === "/api/v1/updates/status") {
        return jsonResponse({
          ok: true,
          enabled: false,
          interval_hours: 24,
          core_release_check_url: "https://api.github.com/repos/10-bones/EDBridge/releases/latest",
          pack_catalog_urls: [],
          last_checked_at: null,
          source: "none",
          core: {
            current_version: "3.0.0",
            latest_version: null,
            tag_name: "",
            update_available: false,
            release_url: "",
            release_name: "",
            published_at: "",
            checked_url: "",
            error: null,
          },
          packs: [],
          core_update_available: false,
          pack_updates_available: 0,
          total_updates_available: 0,
          warnings: [],
        });
      }
      if (url === "/api/v1/updates/check" && opts?.method === "POST") {
        return jsonResponse({
          ok: true,
          enabled: true,
          interval_hours: 12,
          core_release_check_url: "https://example.org/releases/latest",
          pack_catalog_urls: [],
          last_checked_at: "2026-12-24T01:02:03Z",
          source: "manual",
          core: {
            current_version: "3.0.0",
            latest_version: "3.1.0",
            tag_name: "v3.1.0",
            update_available: true,
            release_url: "https://github.com/10-bones/EDBridge/releases/tag/v3.1.0",
            release_name: "ED-Bridge v3.1.0",
            published_at: "2026-12-24T00:00:00Z",
            checked_url: "https://example.org/releases/latest",
            error: null,
          },
          packs: [],
          core_update_available: true,
          pack_updates_available: 0,
          total_updates_available: 1,
          warnings: [],
        });
      }
      if (url === "/api/v1/security" && opts?.method === "PUT") {
        savedBody = JSON.parse(String(opts.body));
        return jsonResponse({ ok: true });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();
    const onSaved = vi.fn();

    await act(async () => {
      root.render(<SecurityNetworkPanel notify={notify} onSaved={onSaved} />);
    });

    const toggle = container.querySelector<HTMLInputElement>("#update-check-enabled-toggle")!;
    expect(toggle.checked).toBe(false);
    await act(async () => {
      toggle.click();
    });

    const intervalInput = container.querySelector<HTMLInputElement>("#update-check-interval-input")!;
    const numSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
      numSetter.call(intervalInput, "12");
      intervalInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const urlInput = container.querySelector<HTMLInputElement>("#core-release-url-input")!;
    await act(async () => {
      numSetter.call(urlInput, "https://example.org/releases/latest");
      urlInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save Security & Network Settings"),
    )!;
    await act(async () => {
      saveBtn.click();
    });

    expect(savedBody).not.toBeNull();
    expect(savedBody.update_check_enabled).toBe(true);
    expect(savedBody.update_check_interval_hours).toBe(12);
    expect(savedBody.core_release_check_url).toBe("https://example.org/releases/latest");

    const checkNowBtn = container.querySelector<HTMLButtonElement>("#security-check-updates-now-btn")!;
    await act(async () => {
      checkNowBtn.click();
    });

    expect(container.querySelector("#security-updates-badge")?.textContent).toContain(
      "1 Update(s) Available",
    );
    expect(container.textContent).toContain("View Core Release");
  });

  it("renders Security Profiles, applies a preset, and saves Prometheus/Audit/Proxy SSO settings", async () => {
    let activeProfile = "personal";
    let savedBody: any = null;
    let appliedProfileBody: any = null;

    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/security" && (!opts?.method || opts.method === "GET")) {
        return jsonResponse({
          auth_mode: "remote",
          require_tls_for_remote_ingest: true,
          trusted_proxies: ["127.0.0.1/32"],
          plugin_trust_mode: activeProfile === "hardened" ? "strict" : "warn",
          require_signed_bus: true,
          security_audit_log_path: "",
          metrics_enabled: false,
          metrics_token_configured: false,
          trusted_proxy_auth_enabled: false,
          trusted_proxy_user_header: "Remote-User",
          trusted_proxy_groups_header: "Remote-Groups",
          trusted_proxy_admin_groups: [],
          trusted_proxy_operator_groups: [],
          trusted_proxy_default_role: "none",
          security_profile: {
            active_profile: activeProfile,
            profiles: [
              {
                profile_id: "personal",
                name: "Personal / Local Dev",
                tagline: "Low-friction loopback",
                audience: "Desktop",
                settings: {
                  auth_mode: "local",
                  require_tls_for_remote_ingest: false,
                  plugin_trust_mode: "warn",
                  skill_trust_mode: "verified",
                  require_signed_bus: true,
                  allow_private_networks: true,
                  require_https_for_remote: false,
                  block_link_local: true,
                  enable_audit_log: false,
                  enable_metrics: false,
                },
              },
              {
                profile_id: "hardened",
                name: "Hardened / Production",
                tagline: "Strict signed packs & monitoring",
                audience: "Production",
                settings: {
                  auth_mode: "remote",
                  require_tls_for_remote_ingest: true,
                  plugin_trust_mode: "strict",
                  skill_trust_mode: "verified",
                  require_signed_bus: true,
                  allow_private_networks: false,
                  require_https_for_remote: true,
                  block_link_local: true,
                  enable_audit_log: true,
                  enable_metrics: true,
                },
              },
            ],
          },
          network: {},
          effective_network: { allow_private_networks: false },
          trusted_publishers: [],
          pack_catalog_urls: [],
        });
      }
      if (url === "/api/v1/security/profile" && opts?.method === "POST") {
        appliedProfileBody = JSON.parse(String(opts.body));
        activeProfile = appliedProfileBody.profile;
        return jsonResponse({
          ok: true,
          applied_profile: activeProfile,
          active_profile: activeProfile,
        });
      }
      if (url === "/api/v1/security" && opts?.method === "PUT") {
        savedBody = JSON.parse(String(opts.body));
        return jsonResponse({ ok: true });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    await act(async () => {
      root.render(<SecurityNetworkPanel notify={vi.fn()} />);
    });

    expect(container.querySelector("#active-security-profile-badge")?.textContent).toContain(
      "Active: personal",
    );

    const applyHardened = container.querySelector<HTMLButtonElement>("#apply-profile-hardened-btn")!;
    await act(async () => {
      applyHardened.click();
    });
    expect(appliedProfileBody).toEqual({ profile: "hardened" });
    expect(container.querySelector("#active-security-profile-badge")?.textContent).toContain(
      "Active: hardened",
    );

    // Toggle Prometheus metrics, set audit path & proxy SSO, and save
    const metricsToggle = container.querySelector<HTMLInputElement>("#metrics-enabled-toggle")!;
    const ssoToggle = container.querySelector<HTMLInputElement>("#proxy-sso-enabled-toggle")!;
    const auditInput = container.querySelector<HTMLInputElement>("#security-audit-log-input")!;
    const adminGrpsInput = container.querySelector<HTMLInputElement>("#proxy-admin-groups-input")!;
    const valSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;

    await act(async () => {
      metricsToggle.click();
      ssoToggle.click();
      valSetter.call(auditInput, "data/security-audit.jsonl");
      auditInput.dispatchEvent(new Event("input", { bubbles: true }));
      valSetter.call(adminGrpsInput, "edbridge-admins, ops-leads");
      adminGrpsInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save Security & Network Settings"),
    )!;
    await act(async () => {
      saveBtn.click();
    });

    expect(savedBody).not.toBeNull();
    expect(savedBody.metrics_enabled).toBe(true);
    expect(savedBody.security_audit_log_path).toBe("data/security-audit.jsonl");
    expect(savedBody.trusted_proxy_auth_enabled).toBe(true);
    expect(savedBody.trusted_proxy_admin_groups).toEqual(["edbridge-admins", "ops-leads"]);
  });
});
