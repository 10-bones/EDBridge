import React, { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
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
import type { Mark as PMMark, Node as PMNode } from "@tiptap/pm/model";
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
  const [, setVersion] = useState(0);
  const listenersRef = extension.options.listenersRef as React.MutableRefObject<Set<() => void>> | undefined;

  useEffect(() => {
    const set = listenersRef?.current;
    if (!set) return;
    const bump = () => setVersion((v) => v + 1);
    set.add(bump);
    return () => {
      set.delete(bump);
    };
  }, [listenersRef]);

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

function createMergeFieldExtension(
  resolverRef: React.MutableRefObject<ResolveFn | undefined>,
  listenersRef: React.MutableRefObject<Set<() => void>>,
) {
  return Node.create({
    name: "mergeField",
    group: "inline",
    inline: true,
    atom: true,
    selectable: true,
    draggable: true,

    addOptions() {
      return { resolverRef, listenersRef };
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

export interface SerializedMarkSpec {
  name: string;
  href?: string;
}

export interface InlineRun {
  text: string;
  marks: SerializedMarkSpec[];
}

const MARK_ORDER = ["link", "bold", "italic", "underline", "strike", "spoiler", "code"] as const;

function wrapDelimited(inner: string, open: string, close: string, trimSpaces: boolean): string {
  if (!inner) return "";
  if (!trimSpaces) return `${open}${inner}${close}`;
  const m = inner.match(/^(\s*)([\s\S]*?)(\s*)$/);
  if (!m || !m[2]) return inner;
  return `${m[1]}${open}${m[2]}${close}${m[3]}`;
}

function getMarkKey(run: InlineRun, markName: string): string | null {
  const found = run.marks.find((m) => m.name === markName);
  if (!found) return null;
  if (markName === "link") return `link:${found.href || "https://"}`;
  return markName;
}

export function serializeInlineRuns(runs: InlineRun[], markIdx = 0): string {
  if (runs.length === 0) return "";
  if (markIdx >= MARK_ORDER.length) {
    return runs.map((r) => r.text).join("");
  }
  const markName = MARK_ORDER[markIdx];
  let out = "";
  let i = 0;

  while (i < runs.length) {
    const key = getMarkKey(runs[i], markName);
    let j = i + 1;
    while (j < runs.length && getMarkKey(runs[j], markName) === key) {
      j += 1;
    }
    const seg = runs.slice(i, j);
    const inner = serializeInlineRuns(seg, markIdx + 1);
    if (!key) {
      out += inner;
    } else if (markName === "link") {
      const href = seg[0].marks.find((m) => m.name === "link")?.href || "https://";
      out += inner ? `[${inner}](${href})` : "";
    } else if (markName === "bold") {
      out += wrapDelimited(inner, "**", "**", true);
    } else if (markName === "italic") {
      out += wrapDelimited(inner, "*", "*", true);
    } else if (markName === "underline") {
      out += wrapDelimited(inner, "__", "__", true);
    } else if (markName === "strike") {
      out += wrapDelimited(inner, "~~", "~~", true);
    } else if (markName === "spoiler") {
      out += wrapDelimited(inner, "||", "||", false);
    } else if (markName === "code") {
      out += wrapDelimited(inner, "`", "`", false);
    }
    i = j;
  }
  return out;
}

function toMarkSpecs(marks: readonly PMMark[]): SerializedMarkSpec[] {
  return marks.map((m) => ({
    name: m.type.name,
    href: m.type.name === "link" ? String(m.attrs.href || "https://") : undefined,
  }));
}

function serializeInlineContent(parent: PMNode): string {
  const runs: InlineRun[] = [];
  parent.forEach((child) => {
    if (child.type.name === "mergeField") {
      const expr = String(child.attrs.expr || "");
      if (expr) runs.push({ text: expr, marks: toMarkSpecs(child.marks || []) });
    } else if (child.type.name === "hardBreak") {
      runs.push({ text: "\n", marks: [] });
    } else if (child.isText) {
      const text = (child.text || "").replace(/\u00a0/g, " ").replace(/\u200b/g, "");
      if (text) runs.push({ text, marks: toMarkSpecs(child.marks || []) });
    }
  });
  return serializeInlineRuns(runs);
}

function serializeBlock(node: PMNode, lines: string[], listIndent = 0): void {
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
    const lang = String(node.attrs.language || "").trim();
    const code = node.textContent.replace(/\r\n/g, "\n").replace(/\n$/, "");
    lines.push("```" + lang + "\n" + code + "\n```");
    return;
  }
  if (name === "blockquote") {
    const inner: string[] = [];
    node.forEach((child) => serializeBlock(child, inner, listIndent));
    for (const l of inner) {
      for (const sub of l.split("\n")) lines.push(`> ${sub}`);
    }
    return;
  }
  if (name === "bulletList") {
    const pad = "  ".repeat(listIndent);
    node.forEach((item) => {
      const textParts: string[] = [];
      const nestedLines: string[] = [];
      item.forEach((child) => {
        if (child.type.name === "bulletList" || child.type.name === "orderedList") {
          serializeBlock(child, nestedLines, listIndent + 1);
        } else {
          serializeBlock(child, textParts, listIndent);
        }
      });
      lines.push(`${pad}- ${textParts.join(" ").trim()}`);
      lines.push(...nestedLines);
    });
    return;
  }
  if (name === "orderedList") {
    const pad = "  ".repeat(listIndent);
    let idx = Number(node.attrs.start || 1);
    node.forEach((item) => {
      const textParts: string[] = [];
      const nestedLines: string[] = [];
      item.forEach((child) => {
        if (child.type.name === "bulletList" || child.type.name === "orderedList") {
          serializeBlock(child, nestedLines, listIndent + 1);
        } else {
          serializeBlock(child, textParts, listIndent);
        }
      });
      lines.push(`${pad}${idx}. ${textParts.join(" ").trim()}`);
      lines.push(...nestedLines);
      idx += 1;
    });
    return;
  }
  // Fallback for any other container node
  node.forEach((child) => serializeBlock(child, lines, listIndent));
}

export function tiptapDocToMarkdown(doc: PMNode, singleLine: boolean): string {
  const lines: string[] = [];
  doc.forEach((child) => serializeBlock(child, lines, 0));
  if (singleLine) {
    return lines.join(" ").replace(/\r?\n/g, " ");
  }
  return lines.join("\n").replace(/\n{3,}/g, "\n\n");
}

export function markdownToTipTapHtml(md: string, singleLine: boolean): string {
  if (!md) return "<p></p>";
  const raw = markdownToVisualHtml(md, singleLine);
  if (singleLine) {
    return `<p>${raw}</p>`;
  }
  // Convert top-level plain <div> lines from markdownToVisualHtml into <p> for TipTap StarterKit
  // without touching <div class="edb-subtext" data-subtext="1">...</div> blocks.
  return raw
    .replace(/<div><br><\/div>/g, "<p></p>")
    .replace(/<div>([\s\S]*?)<\/div>/g, "<p>$1</p>");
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
    const listenersRef = useRef<Set<() => void>>(new Set());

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
        createMergeFieldExtension(resolverRef, listenersRef),
        Placeholder.configure({ placeholder }),
      ],
      [singleLine, placeholder],
    );

    const editorProps = useMemo(
      () => ({
        attributes: {
          class: `rich-merge-editor tiptap-merge-editor ${singleLine ? "rich-single" : "rich-multi"}`,
        },
        handleKeyDown: (_view: unknown, event: KeyboardEvent) => {
          if (singleLine && event.key === "Enter") {
            event.preventDefault();
            return true;
          }
          return false;
        },
        transformPastedText: (text: string) =>
          singleLine ? text.replace(/\r?\n/g, " ") : text,
      }),
      [singleLine],
    );

    const editor = useEditor({
      extensions,
      content: markdownToTipTapHtml(value, singleLine),
      editorProps,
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

    // Sync external value updates (template switches, presets, Reset, etc.) without polluting undo history
    useEffect(() => {
      if (!editor) return;
      if (value === lastEmittedRef.current) return;
      lastEmittedRef.current = value;
      editor
        .chain()
        .setMeta("addToHistory", false)
        .setContent(markdownToTipTapHtml(value, singleLine), { emitUpdate: false })
        .run();
    }, [editor, value, singleLine]);

    // Notify mounted React MergeFieldView pills when sample event preview resolver changes
    useEffect(() => {
      listenersRef.current.forEach((bump) => bump());
    }, [resolvePreview]);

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
          if (!singleLine) chain.splitBlock().splitBlock().run();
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
              chain
                .insertContent({
                  type: "text",
                  text: "link",
                  marks: [{ type: "link", attrs: { href: trimmed } }],
                })
                .run();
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
