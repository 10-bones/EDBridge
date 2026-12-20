import React from "react";
import { BuiltinRichAdapter } from "./BuiltinRichAdapter";
import { IframeEditorAdapter } from "./IframeEditorAdapter";
import { MarkdownSourceAdapter } from "./MarkdownSourceAdapter";
import type { EditorPluginDescriptor, PluginEditorManifestEntry } from "./types";

const LazyTipTapAdapter = React.lazy(() => import("./TipTapEditorAdapter"));

export const EDITOR_PREF_STORAGE_KEY = "edbridge_editor_plugin_v1";
export const DEFAULT_EDITOR_ID = "builtin.tiptap";

export const BUILTIN_EDITORS: EditorPluginDescriptor[] = [
  {
    id: "builtin.tiptap",
    label: "Visual (TipTap)",
    description:
      "ProseMirror-backed rich editor with atomic inline merge-field pills, undo/redo, and full Markdown round-trip.",
    source: "builtin",
    supportsSingleLine: true,
    supportsMergePills: true,
    supportsFormats: ["commonmark", "discord_markdown", "html", "plain"],
    component: LazyTipTapAdapter,
  },
  {
    id: "builtin.rich",
    label: "Visual (Lite)",
    description: "Lightweight zero-dependency visual mail-merge editor with inline field pills.",
    source: "builtin",
    supportsSingleLine: true,
    supportsMergePills: true,
    supportsFormats: ["commonmark", "discord_markdown", "plain"],
    component: BuiltinRichAdapter,
  },
  {
    id: "builtin.markdown",
    label: "Markdown",
    description: "Raw CommonMark + {{field}} template source editor.",
    source: "builtin",
    supportsSingleLine: true,
    supportsMergePills: false,
    supportsFormats: ["commonmark", "discord_markdown", "html", "plain", "json", "slack_mrkdwn"],
    component: MarkdownSourceAdapter,
  },
];

export function buildEditorRegistry(
  pluginEditors: PluginEditorManifestEntry[] = [],
): EditorPluginDescriptor[] {
  const byId = new Map<string, EditorPluginDescriptor>();
  for (const ed of BUILTIN_EDITORS) {
    byId.set(ed.id, ed);
  }
  for (const p of pluginEditors) {
    if (!p?.editor_id || byId.has(p.editor_id)) continue;
    byId.set(p.editor_id, {
      id: p.editor_id,
      label: p.label || p.editor_id,
      description: p.description || `Editor contributed by plugin '${p.plugin_id}'.`,
      source: "plugin",
      pluginId: p.plugin_id,
      entryUrl: p.entry_url || "",
      supportsSingleLine: p.supports_single_line !== false,
      supportsMergePills: p.supports_merge_pills !== false,
      supportsFormats: p.supports_formats || ["commonmark", "discord_markdown", "plain"],
      component: IframeEditorAdapter,
      pluginMeta: p,
    });
  }
  return Array.from(byId.values());
}

export function resolveEditorDescriptor(
  registry: EditorPluginDescriptor[],
  requestedId: string,
): EditorPluginDescriptor {
  return (
    registry.find((e) => e.id === requestedId) ||
    registry.find((e) => e.id === DEFAULT_EDITOR_ID) ||
    BUILTIN_EDITORS[BUILTIN_EDITORS.length - 1]
  );
}

export function loadSavedEditorId(): string {
  try {
    const saved = localStorage.getItem(EDITOR_PREF_STORAGE_KEY);
    if (saved) return saved;
  } catch {
    // ignore storage errors
  }
  return DEFAULT_EDITOR_ID;
}

export function saveEditorId(editorId: string): void {
  try {
    localStorage.setItem(EDITOR_PREF_STORAGE_KEY, editorId);
  } catch {
    // ignore storage errors
  }
}
