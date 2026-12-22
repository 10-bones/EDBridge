// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { resolveAllowedTabApiPath } from "../SandboxedPluginTab";

describe("resolveAllowedTabApiPath (sandboxed plugin tab API proxy allowlist)", () => {
  it("allows read-only operational GET endpoints with optional query parameters", () => {
    expect(resolveAllowedTabApiPath("/api/v1/targets", "GET", "my_plugin")).toBe("/api/v1/targets");
    expect(
      resolveAllowedTabApiPath("/api/v1/sources/overview?limit=10", "GET", "my_plugin"),
    ).toBe("/api/v1/sources/overview?limit=10");
    expect(resolveAllowedTabApiPath("/api/v1/entities?kind=build", "GET", "my_plugin")).toBe(
      "/api/v1/entities?kind=build",
    );
    expect(resolveAllowedTabApiPath("/api/v1/campaigns", "GET", "my_plugin")).toBe(
      "/api/v1/campaigns",
    );
    expect(resolveAllowedTabApiPath("/api/v1/health", "GET", "my_plugin")).toBe("/api/v1/health");
  });

  it("allows POST target poll and same-plugin action endpoints only", () => {
    expect(resolveAllowedTabApiPath("/api/v1/targets/target_1/poll", "POST", "my_plugin")).toBe(
      "/api/v1/targets/target_1/poll",
    );
    expect(
      resolveAllowedTabApiPath("/api/v1/plugins/my_plugin/actions/refresh", "POST", "my_plugin"),
    ).toBe("/api/v1/plugins/my_plugin/actions/refresh");
  });

  it("blocks cross-plugin actions, admin/write routes, and traversal tricks", () => {
    // Cross-plugin action invocation
    expect(
      resolveAllowedTabApiPath("/api/v1/plugins/other_plugin/actions/pwn", "POST", "my_plugin"),
    ).toBeNull();
    // Missing tabPluginId
    expect(
      resolveAllowedTabApiPath("/api/v1/plugins/my_plugin/actions/refresh", "POST", ""),
    ).toBeNull();
    // Sensitive admin / write routes
    expect(resolveAllowedTabApiPath("/api/v1/users", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/config", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/packs/install", "POST", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/routes/r1/trigger", "POST", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/ai/chat", "POST", "my_plugin")).toBeNull();
    // Disallowed HTTP methods
    expect(resolveAllowedTabApiPath("/api/v1/targets", "DELETE", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/targets/t1/poll", "GET", "my_plugin")).toBeNull();
    // Dot-segment & encoded path-traversal smuggling
    expect(resolveAllowedTabApiPath("/api/v1/./users", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/targets/../users", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/%2e%2e/config", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/targets/%2f/poll", "POST", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("/api/v1/targets\\..\\users", "GET", "my_plugin")).toBeNull();
    // Protocol-relative & external URLs
    expect(resolveAllowedTabApiPath("//evil.example/api/v1/targets", "GET", "my_plugin")).toBeNull();
    expect(resolveAllowedTabApiPath("https://evil.example/api/v1/targets", "GET", "my_plugin")).toBeNull();
  });
});
