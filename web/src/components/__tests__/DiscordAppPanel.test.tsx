// @vitest-environment jsdom
import React, { act } from "react";
import { createRoot, Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DiscordAppPanel } from "../DiscordAppPanel";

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

function setSelectValue(select: HTMLSelectElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")?.set;
  setter?.call(select, value);
  select.dispatchEvent(new Event("change", { bubbles: true }));
}

function baseStatus(overrides: Record<string, any> = {}) {
  return {
    config: {
      enabled: true,
      mode: "gateway",
      application_id: "123456789012345678",
      public_key: "",
      bot_token: "••••••••",
      api_base_url: "https://discord.com/api/v10",
      guild_ids: ["111"],
      admin_role_ids: ["999"],
      role_routes: { "555": ["status_card"] },
      allow_all_routes_for_roles: false,
      register_commands_on_start: true,
      command_name: "edbridge",
      ...overrides,
    },
    has_bot_token: true,
    interactions_path: "/discord/interactions",
    routes: ["status_card", "digest"],
    slash_commands: [
      {
        name: "edbridge",
        description: "Control ED-Bridge",
        options: [{ name: "status", description: "Show status" }],
      },
    ],
  };
}

describe("DiscordAppPanel configuration & validation", () => {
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

  it("blocks invalid Ed25519 public key and disables slash command registration while dirty", async () => {
    const fetchMock = vi.fn(async (url: string, opts?: RequestInit) => {
      if (url === "/api/v1/interfaces/discord-app" && (!opts?.method || opts.method === "GET")) {
        return jsonResponse(baseStatus());
      }
      if (url === "/api/v1/interfaces/discord-app" && opts?.method === "PUT") {
        const body = JSON.parse(String(opts.body));
        return jsonResponse({ ok: true, ...baseStatus(body) });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const notify = vi.fn();

    await act(async () => {
      root.render(<DiscordAppPanel notify={notify} />);
    });

    const registerBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Register Slash Commands"),
    )!;
    const saveBtn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Save & Reload"),
    )!;
    expect(registerBtn.disabled).toBe(false);

    // Entering a malformed public key marks form dirty (disabling register) and fails validation
    const pubInput = container.querySelector<HTMLInputElement>(
      'input[placeholder*="64-character hex"]',
    )!;
    await act(async () => {
      setInputValue(pubInput, "not-a-valid-hex-key");
    });
    expect(registerBtn.disabled).toBe(true);

    await act(async () => {
      saveBtn.click();
    });
    expect(notify).toHaveBeenCalledWith(
      "Ed25519 Public Key must be a 64-character hex string",
      true,
    );
    expect(
      fetchMock.mock.calls.filter(([, opts]) => opts?.method === "PUT"),
    ).toHaveLength(0);

    // Switching to HTTP mode with valid 64-hex public key saves cleanly
    const modeSelect = container.querySelector<HTMLSelectElement>("select")!;
    const validKey = "a".repeat(64);
    await act(async () => {
      setSelectValue(modeSelect, "http");
      setInputValue(pubInput, validKey);
    });
    await act(async () => {
      saveBtn.click();
    });

    const putCall = fetchMock.mock.calls.find(([, opts]) => opts?.method === "PUT");
    expect(putCall).toBeDefined();
    const sent = JSON.parse(String(putCall![1]?.body));
    expect(sent.mode).toBe("http");
    expect(sent.public_key).toBe(validKey);
    // Masked token must not be overwritten with sentinel string
    expect(sent.bot_token).toBeUndefined();
    expect(notify).toHaveBeenCalledWith("Saved Discord Bot interface configuration");
    expect(registerBtn.disabled).toBe(false);
  });
});
