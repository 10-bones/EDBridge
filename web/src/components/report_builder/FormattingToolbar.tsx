import React from "react";
import {
  Clock,
  Code,
  CornerDownLeft,
  FileCode,
  Link,
  List,
  ListOrdered,
  Minus,
  Pilcrow,
  Quote,
  Sigma,
  Split,
  Table2,
} from "lucide-react";
import type { EditorFormatAction, EditorPluginDescriptor } from "../../editors/types";

interface Props {
  activeEditor: EditorPluginDescriptor;
  editorRegistry: EditorPluginDescriptor[];
  activeBuilder: "loop" | "agg" | "if" | null;
  onKeepFocus: (e: React.MouseEvent) => void;
  onSelectEditor: (id: string) => void;
  onFormat: (action: EditorFormatAction) => void;
  onInsertTimestamp: () => void;
  onToggleBuilder: (kind: "loop" | "agg" | "if") => void;
}

export const FormattingToolbar: React.FC<Props> = ({
  activeEditor,
  editorRegistry,
  activeBuilder,
  onKeepFocus,
  onSelectEditor,
  onFormat,
  onInsertTimestamp,
  onToggleBuilder,
}) => (
  <div className="toolbar-md" onMouseDown={onKeepFocus}>
    <div
      className="row"
      style={{ gap: 4, marginRight: 4 }}
      onMouseDown={(e) => e.stopPropagation()}
    >
      <select
        aria-label="Active Editor Plugin"
        title={activeEditor.description}
        value={activeEditor.id}
        onChange={(e) => onSelectEditor(e.target.value)}
        style={{
          fontSize: "0.76rem",
          padding: "0.18rem 0.45rem",
          minWidth: 132,
          height: 26,
        }}
      >
        {editorRegistry.map((ed) => (
          <option key={ed.id} value={ed.id}>
            {ed.source === "plugin" ? `🔌 ${ed.label}` : ed.label}
          </option>
        ))}
      </select>
    </div>

    <span className="toolbar-sep" />

    <button type="button" className="sm" title="Bold (Ctrl+B)" onClick={() => onFormat("bold")}>
      <b>B</b>
    </button>
    <button type="button" className="sm" title="Italic (Ctrl+I)" onClick={() => onFormat("italic")}>
      <i>I</i>
    </button>
    <button type="button" className="sm" title="Underline (Ctrl+U)" onClick={() => onFormat("underline")}>
      <u>U</u>
    </button>
    <button type="button" className="sm" title="Strikethrough" onClick={() => onFormat("strike")}>
      <s>S</s>
    </button>
    <button type="button" className="sm" title="Inline code (Ctrl+E)" onClick={() => onFormat("code")}>
      <Code size={13} />
    </button>
    <button type="button" className="sm" title="Code block" onClick={() => onFormat("codeblock")}>
      <FileCode size={13} />
    </button>
    <button type="button" className="sm" title="Spoiler" onClick={() => onFormat("spoiler")}>
      ||
    </button>

    <span className="toolbar-sep" />

    <button type="button" className="sm" title="Heading 1" onClick={() => onFormat("h1")}>
      H1
    </button>
    <button type="button" className="sm" title="Heading 2" onClick={() => onFormat("h2")}>
      H2
    </button>
    <button type="button" className="sm" title="Heading 3" onClick={() => onFormat("h3")}>
      H3
    </button>
    <button
      type="button"
      className="sm"
      title="Subtext (small muted line)"
      onClick={() => onFormat("subtext")}
    >
      Sub
    </button>
    <button type="button" className="sm" title="Bullet list" onClick={() => onFormat("ul")}>
      <List size={13} />
    </button>
    <button type="button" className="sm" title="Numbered list" onClick={() => onFormat("ol")}>
      <ListOrdered size={13} />
    </button>
    <button type="button" className="sm" title="Blockquote" onClick={() => onFormat("quote")}>
      <Quote size={13} />
    </button>
    <button type="button" className="sm" title="Divider line" onClick={() => onFormat("hr")}>
      <Minus size={13} />
    </button>

    <span className="toolbar-sep" />

    <button type="button" className="sm" title="Insert new line" onClick={() => onFormat("newline")}>
      <CornerDownLeft size={13} /> Line
    </button>
    <button
      type="button"
      className="sm"
      title="Insert blank line (paragraph break)"
      onClick={() => onFormat("gap")}
    >
      <Pilcrow size={12} /> Gap
    </button>
    <button type="button" className="sm" title="Insert link" onClick={() => onFormat("link")}>
      <Link size={12} />
    </button>
    <button
      type="button"
      className="sm"
      title="Insert relative timestamp"
      onClick={onInsertTimestamp}
    >
      <Clock size={12} />
    </button>

    <span className="toolbar-sep" />

    <button
      type="button"
      className={`sm ${activeBuilder === "loop" ? "primary" : ""}`}
      title="Insert repeating list or aligned table (#each)"
      onClick={() => onToggleBuilder("loop")}
    >
      <Table2 size={12} /> Loop / Table
    </button>
    <button
      type="button"
      className={`sm ${activeBuilder === "agg" ? "primary" : ""}`}
      title="Insert aggregate (sum, avg, min, max, count)"
      onClick={() => onToggleBuilder("agg")}
    >
      <Sigma size={12} /> Aggregate
    </button>
    <button
      type="button"
      className={`sm ${activeBuilder === "if" ? "primary" : ""}`}
      title="Insert conditional (#if / #else)"
      onClick={() => onToggleBuilder("if")}
    >
      <Split size={12} /> If / Else
    </button>
  </div>
);
