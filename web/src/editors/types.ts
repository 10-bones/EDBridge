import type React from "react";
import type { DestinationFormatSpec } from "../api";
import type { RichFormatAction } from "../components/RichMergeEditor";

export type EditorFormatAction = RichFormatAction;

export interface MergePillPreview {
  label: string;
  preview: string;
  missing: boolean;
}

export interface EditorHandle {
  focus: () => void;
  insertSnippet: (snippet: string) => void;
  applyFormat: (action: EditorFormatAction) => void;
}

export interface PluginEditorManifestEntry {
  plugin_id: string;
  editor_id: string;
  label: string;
  description?: string;
  kind?: "iframe";
  entry_asset?: string;
  entry_url?: string;
  supports_formats?: string[];
  supports_single_line?: boolean;
  supports_merge_pills?: boolean;
  version?: string;
}

export interface EditorAdapterProps {
  value: string;
  onChange: (nextMarkdown: string) => void;
  onFocus?: () => void;
  placeholder?: string;
  singleLine?: boolean;
  minHeight?: number;
  style?: React.CSSProperties;
  resolvePreview?: (expr: string) => MergePillPreview;
  formatSpec?: DestinationFormatSpec;
  pluginMeta?: PluginEditorManifestEntry;
}

export type EditorAdapterComponent = React.ComponentType<
  EditorAdapterProps & React.RefAttributes<EditorHandle>
>;

export interface EditorPluginDescriptor {
  id: string;
  label: string;
  description: string;
  source: "builtin" | "plugin";
  pluginId?: string;
  entryUrl?: string;
  supportsSingleLine: boolean;
  supportsMergePills: boolean;
  supportsFormats: string[];
  component: EditorAdapterComponent;
  pluginMeta?: PluginEditorManifestEntry;
}
