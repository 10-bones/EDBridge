import React, { forwardRef, useEffect, useImperativeHandle, useMemo, useRef } from "react";
import { Mark, Node, mergeAttributes } from "@tiptap/core";
import Placeholder from "@tiptap/extension-placeholder";
import StarterKit from "@tiptap/starter-kit";
import {
  EditorContent,
  NodeViewWrapper,
  ReactNodeViewRenderer,
  useEditor,
  type NodeViewProps,
} from "@tiptap/react";
import type { Node as PMNode } from "@tiptap/pm/model";
import { markdownToVisualHtml } from "../components/RichMergeEditor";
import type {
  EditorAdapterProps,
  EditorFormatAction,
  EditorHandle,
  MergePillPreview,
} from "./types";

type ResolveFn = (expr: string) => MergePillPreview;

function defaultLabelForExpr(expr: string): string {
  const m = expr.match(/^\{\{\s*(.+?)\s*\}\}$/);
  const inner = (m ? m[1] : expr).trim();
  if (/^(#if|#each|\/if|\/each|else)\b/.test(inner)) return inner;
  const head = inner.split("|")[0].trim();
  const fnMatch = head.match(/^([a-z]+)\((.+)\)$/i);
  const path = fnMatch ? fnMatch[2].split(",")[0].trim() : head;
  const parts = path.replace(/\[\]/g, "").split(".").filter(Boolean);
  const last = parts[parts.length - 1] || head;
  const pretty = last
    .replace(/_/g, " ")
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .replace(/\b\w/g, (c) => c.toUpperCase());
  return fnMatch ? `${fnMatch[1]}(${pretty})` : pretty;
}

const MergeFieldView: React.FC<NodeViewProps> = ({ node, deleteNode, extension }) => {
  const expr = String(node.attrs.expr || "");
  const m = expr.match(/^\{\{\s*(.+?)\s*\}\}$/);
  const inner = (m ? m[1] : expr).trim();
  const isBlock = /^(#if|#each|\/if|\/each|else)\b/.test(inner);
  const resolverRef = extension.options.resolverRef as React.MutableRefObject<
    ResolveFn | undefined
  >;
  const resolvePreview = resolverRef?.current;

  if (isBlock) {
    return (
      <NodeViewWrapper
        as="span"
        className="merge-pill merge-pill-block"
        contentEditable={false}
        data-expr={expr}
        title={`Template control block: ${expr}`}
      >
        <span>{inner}</span>
        <span
          className="merge-pill-x"
          title="Remove block"
          onMouseDown={(e) => {
            e.preventDefault();
            e.stopPropagation();
            deleteNode();
          }}
        >
          ×
        </span>
      </NodeViewWrapper>
    );
  }

  const info: MergePillPreview = resolvePreview
    ? resolvePreview(expr)
    : { label: defaultLabelForExpr(expr), preview: "", missing: false };
  const cls = `merge-pill${info.missing ? " merge-pill-missing" : ""}`;
  const tip = info.missing
    ? `${expr} — missing on current trigger event`
    : info.preview
      ? `${expr} → ${info.preview}`
      : expr;

  return (
    <NodeViewWrapper
      as="span"
      className={cls}
      contentEditable={false}
      data-expr={expr}
      title={tip}
    >
      <span className="merge-pill-name">{info.label}</span>
      {info.preview && <span className="merge-pill-val">{info.preview}</span>}
      <span
        className="merge-pill-x"
        title="Remove field"
        onMouseDown={(e) => {
          e.preventDefault();
          e.stopPropagation();
          deleteNode();
        }}
      >
        ×
      </span>
    </NodeViewWrapper>
  );
};

function createMergeFieldExtension(resolverRef: React.MutableRefObject<ResolveFn | undefined>) {
  return Node.create({
    name: "mergeField",
    group: "inline",
    inline: true,
    atom: true,
    selectable: true,
    draggable: true,

    addOptions() {
      return { resolverRef };
    },

    addAttributes() {
      return {
        expr: {
          default: "",
          parseHTML: (el) => el.getAttribute("data-expr") || "",
          renderHTML: (attrs) => ({ "data-expr": attrs.expr }),
        },
      };
    },

    parseHTML() {
      return [{ tag: "span[data-expr]" }];
    },

    renderHTML({ HTMLAttributes }) {
      return ["span", mergeAttributes({ class: "merge-pill" }, HTMLAttributes)];
    },

    addNodeView() {
      return ReactNodeViewRenderer(MergeFieldView);
    },
  });
}

const SpoilerMark = Mark.create({
  name: "spoiler",

  parseHTML() {
    return [{ tag: 'span[data-spoiler="1"]' }];
  },

  renderHTML({ HTMLAttributes }) {
    return [
      "span",
      mergeAttributes({ class: "edb-spoiler", "data-spoiler": "1" }, HTMLAttributes),
      0,
    ];
  },
});

const SubtextBlock = Node.create({
  name: "subtext",
  group: "block",
  content: "inline*",

  parseHTML() {
    return [{ tag: 'div[data-subtext="1"]' }];
  },

  renderHTML({ HTMLAttributes }) {
    return [
      "div",
      mergeAttributes({ class: "edb-subtext", "data-subtext": "1" }, HTMLAttributes),
      0,
    ];
  },
});

function serializeInlineNode(node: PMNode): string {
  if (node.type.name === "mergeField") {
    return String(node.attrs.expr || "");
  }
  if (node.type.name === "hardBreak") {
    return "\n";
  }
  if (!node.isText) {
    return "";
  }
  let text = (node.text || "").replace(/\u00a0/g, " ").replace(/\u200b/g, "");
  if (!text) return "";

  const marks = node.marks || [];
  // Apply inner-to-outer marks deterministically
  const hasCode = marks.some((m) => m.type.name === "code");
  if (hasCode) {
    text = `\`${text}\``;
  }
  const linkMark = marks.find((m) => m.type.name === "link");
  if (linkMark) {
    const href = String(linkMark.attrs.href || "https://");
    text = `[${text}](${href})`;
  }
  if (marks.some((m) => m.type.name === "spoiler")) text = `||${text}||`;
  if (marks.some((m) => m.type.name === "strike")) text = `~~${text}~~`;
  if (marks.some((m) => m.type.name === "underline")) text = `__${text}__`;
  if (marks.some((m) => m.type.name === "italic")) text = `*${text}*`;
  if (marks.some((m) => m.type.name === "bold")) text = `**${text}**`;
  return text;
}

function serializeInlineContent(parent: PMNode): string {
  let out = "";
  parent.forEach((child) => {
    out += serializeInlineNode(child);
  });
  return out;
}

function serializeBlock(node: PMNode, lines: string[]): void {
  const name = node.type.name;
  if (name === "paragraph") {
    lines.push(serializeInlineContent(node));
    return;
  }
  if (name === "heading") {
    const level = Math.max(1, Math.min(3, Number(node.attrs.level || 1)));
    lines.push(`${"#".repeat(level)} ${serializeInlineContent(node).trim()}`);
    return;
  }
  if (name === "subtext") {
    lines.push(`-# ${serializeInlineContent(node).trim()}`);
    return;
  }
  if (name === "horizontalRule") {
    lines.push("---");
    return;
  }
  if (name === "codeBlock") {
    const code = node.textContent.replace(/\r\n/g, "\n").replace(/\n$/, "");
    lines.push("```\n" + code + "\n```");
    return;
  }
  if (name === "blockquote") {
    const inner: string[] = [];
    node.forEach((child) => serializeBlock(child, inner));
    for (const l of inner) {
      for (const sub of l.split("\n")) lines.push(`> ${sub}`);
    }
    return;
  }
  if (name === "bulletList") {
    node.forEach((item) => {
      const inner: string[] = [];
      item.forEach((child) => serializeBlock(child, inner));
      lines.push(`- ${inner.join(" ").trim()}`);
    });
    return;
  }
  if (name === "orderedList") {
    let idx = Number(node.attrs.start || 1);
    node.forEach((item) => {
      const inner: string[] = [];
      item.forEach((child) => serializeBlock(child, inner));
      lines.push(`${idx}. ${inner.join(" ").trim()}`);
      idx += 1;
    });
    return;
  }
  // Fallback for any other container node
  node.forEach((child) => serializeBlock(child, lines));
}

export function tiptapDocToMarkdown(doc: PMNode, singleLine: boolean): string {
  const lines: string[] = [];
  doc.forEach((child) => serializeBlock(child, lines));
  if (singleLine) {
    return lines.join(" ").replace(/\r?\n/g, " ");
  }
  return lines.join("\n").replace(/\n{3,}/g, "\n\n");
}

function markdownToTipTapHtml(md: string, singleLine: boolean): string {
  if (!md) return singleLine ? "<p></p>" : "<p></p>";
  const raw = markdownToVisualHtml(md, singleLine);
  if (singleLine) {
    return `<p>${raw}</p>`;
  }
  // Convert top-level <div> lines from markdownToVisualHtml into <p> for TipTap StarterKit
  return raw
    .replace(/<div><br><\/div>/g, "<p></p>")
    .replace(/<div>/g, "<p>")
    .replace(/<\/div>/g, "</p>");
}

const TipTapEditorAdapter = forwardRef<EditorHandle, EditorAdapterProps>(
  function TipTapEditorAdapter(
    {
      value,
      onChange,
      onFocus,
      placeholder = "",
      singleLine = false,
      minHeight = 135,
      style,
      resolvePreview,
    },
    ref,
  ) {
    const resolverRef = useRef<ResolveFn | undefined>(resolvePreview);
    resolverRef.current = resolvePreview;

    const lastEmittedRef = useRef<string>(value);
    const onChangeRef = useRef(onChange);
    onChangeRef.current = onChange;
    const onFocusRef = useRef(onFocus);
    onFocusRef.current = onFocus;

    const extensions = useMemo(
      () => [
        StarterKit.configure({
          heading: singleLine ? false : { levels: [1, 2, 3] },
          bulletList: singleLine ? false : {},
          orderedList: singleLine ? false : {},
          blockquote: singleLine ? false : {},
          codeBlock: singleLine ? false : {},
          horizontalRule: singleLine ? false : {},
          link: {
            openOnClick: false,
            autolink: false,
            HTMLAttributes: { rel: "noopener noreferrer" },
          },
        }),
        SpoilerMark,
        ...(singleLine ? [] : [SubtextBlock]),
        createMergeFieldExtension(resolverRef),
        Placeholder.configure({ placeholder }),
      ],
      [singleLine, placeholder],
    );

    const editor = useEditor({
      extensions,
      content: markdownToTipTapHtml(value, singleLine),
      editorProps: {
        attributes: {
          class: `rich-merge-editor tiptap-merge-editor ${singleLine ? "rich-single" : "rich-multi"}`,
        },
        handleKeyDown: (_view, event) => {
          if (singleLine && event.key === "Enter") {
            event.preventDefault();
            return true;
          }
          return false;
        },
      },
      onFocus: () => {
        onFocusRef.current?.();
      },
      onUpdate: ({ editor: ed }) => {
        const md = tiptapDocToMarkdown(ed.state.doc, singleLine);
        if (md !== lastEmittedRef.current) {
          lastEmittedRef.current = md;
          onChangeRef.current(md);
        }
      },
    });

    // Sync external value updates (template switches, presets, Reset, etc.)
    useEffect(() => {
      if (!editor) return;
      if (value === lastEmittedRef.current) return;
      lastEmittedRef.current = value;
      editor.commands.setContent(markdownToTipTapHtml(value, singleLine), {
        emitUpdate: false,
      });
    }, [editor, value, singleLine]);

    // Trigger lightweight node-view repaint when sample event preview resolver changes
    useEffect(() => {
      if (!editor) return;
      editor.view.dispatch(editor.state.tr.setMeta("refreshMergePills", true));
    }, [editor, resolvePreview]);

    const insertSnippet = (snippet: string) => {
      if (!editor) return;
      const clean = singleLine ? snippet.replace(/\r?\n/g, " ") : snippet;
      const html = markdownToTipTapHtml(clean, true).replace(/^<p>|<\/p>$/g, "");
      if (clean.includes("\n") && !singleLine) {
        editor.chain().focus().insertContent(markdownToTipTapHtml(clean, false)).run();
      } else {
        editor.chain().focus().insertContent(html).run();
      }
    };

    const applyFormat = (action: EditorFormatAction) => {
      if (!editor) return;
      const chain = editor.chain().focus();
      switch (action) {
        case "bold":
          chain.toggleBold().run();
          break;
        case "italic":
          chain.toggleItalic().run();
          break;
        case "underline":
          chain.toggleUnderline().run();
          break;
        case "strike":
          chain.toggleStrike().run();
          break;
        case "code":
          chain.toggleCode().run();
          break;
        case "codeblock":
          if (singleLine) chain.toggleCode().run();
          else chain.toggleCodeBlock().run();
          break;
        case "spoiler":
          chain.toggleMark("spoiler").run();
          break;
        case "h1":
          if (!singleLine) chain.toggleHeading({ level: 1 }).run();
          break;
        case "h2":
          if (!singleLine) chain.toggleHeading({ level: 2 }).run();
          break;
        case "h3":
          if (!singleLine) chain.toggleHeading({ level: 3 }).run();
          break;
        case "subtext":
          if (!singleLine) {
            if (editor.isActive("subtext")) chain.setParagraph().run();
            else chain.setNode("subtext").run();
          }
          break;
        case "ul":
          if (!singleLine) chain.toggleBulletList().run();
          break;
        case "ol":
          if (!singleLine) chain.toggleOrderedList().run();
          break;
        case "quote":
          if (!singleLine) chain.toggleBlockquote().run();
          break;
        case "hr":
          if (!singleLine) chain.setHorizontalRule().run();
          break;
        case "newline":
          if (!singleLine) chain.setHardBreak().run();
          break;
        case "gap":
          if (!singleLine) chain.splitBlock().run();
          break;
        case "link": {
          const prev = editor.getAttributes("link").href || "https://";
          const url = window.prompt("Link URL (https://...)", prev);
          if (url === null) return;
          const trimmed = url.trim();
          if (!trimmed) {
            chain.unsetLink().run();
          } else if (/^https?:\/\/|^mailto:/i.test(trimmed)) {
            if (editor.state.selection.empty) {
              chain.insertContent(`<a href="${trimmed}">link</a>`).run();
            } else {
              chain.setLink({ href: trimmed }).run();
            }
          }
          break;
        }
      }
    };

    useImperativeHandle(ref, () => ({
      focus: () => editor?.commands.focus(),
      insertSnippet,
      applyFormat,
    }));

    return (
      <div
        className="tiptap-editor-shell"
        style={{
          minHeight: singleLine ? undefined : minHeight,
          ...style,
        }}
      >
        <EditorContent editor={editor} />
      </div>
    );
  },
);

export default TipTapEditorAdapter;
