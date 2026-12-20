// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { Editor, Mark, Node, mergeAttributes } from "@tiptap/core";
import StarterKit from "@tiptap/starter-kit";
import {
  markdownToTipTapHtml,
  serializeInlineRuns,
  tiptapDocToMarkdown,
  type InlineRun,
} from "../TipTapEditorAdapter";
import {
  DEFAULT_EDITOR_ID,
  buildEditorRegistry,
  resolveEditorDescriptor,
} from "../registry";

const TestMergeField = Node.create({
  name: "mergeField",
  group: "inline",
  inline: true,
  atom: true,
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
});

const TestSpoilerMark = Mark.create({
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

const TestSubtextBlock = Node.create({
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

function roundTripTipTap(md: string, singleLine = false): string {
  const editor = new Editor({
    extensions: [
      StarterKit.configure({
        heading: { levels: [1, 2, 3] },
        link: { openOnClick: false },
      }),
      TestMergeField,
      TestSpoilerMark,
      TestSubtextBlock,
    ],
    content: markdownToTipTapHtml(md, singleLine),
  });
  try {
    return tiptapDocToMarkdown(editor.state.doc, singleLine);
  } finally {
    editor.destroy();
  }
}

describe("TipTap inline run serializer", () => {
  it("coalesces marks across adjacent merge fields and text runs", () => {
    const runs: InlineRun[] = [
      { text: "{{inventory.total | number}}", marks: [{ name: "bold" }] },
      { text: "t", marks: [{ name: "bold" }] },
    ];
    expect(serializeInlineRuns(runs)).toBe("**{{inventory.total | number}}t**");
  });

  it("serializes inline code, bold, spoiler, underline, strike, italic, and nested links", () => {
    const runs: InlineRun[] = [
      { text: "{{progress.percent | progress_bar:12}}", marks: [{ name: "code" }] },
      { text: " ", marks: [] },
      { text: "{{progress.percent | percent}}", marks: [{ name: "bold" }] },
      { text: " ", marks: [] },
      {
        text: "click ",
        marks: [{ name: "link", href: "https://example.test/?a=1&b=2" }],
      },
      {
        text: "here",
        marks: [
          { name: "link", href: "https://example.test/?a=1&b=2" },
          { name: "bold" },
        ],
      },
      { text: " ", marks: [] },
      { text: "{{secret.val}}", marks: [{ name: "spoiler" }] },
      { text: " ", marks: [] },
      { text: "old", marks: [{ name: "strike" }] },
      { text: " ", marks: [] },
      { text: "under", marks: [{ name: "underline" }] },
      { text: " ", marks: [] },
      { text: "em", marks: [{ name: "italic" }] },
    ];
    expect(serializeInlineRuns(runs)).toBe(
      "`{{progress.percent | progress_bar:12}}` **{{progress.percent | percent}}** " +
        "[click **here**](https://example.test/?a=1&b=2) ||{{secret.val}}|| ~~old~~ __under__ *em*",
    );
  });
});

describe("markdownToTipTapHtml", () => {
  it("preserves subtext div attributes without replacing closing tag with </p>", () => {
    const html = markdownToTipTapHtml("Hello\n-# small footer\nWorld", false);
    expect(html).toContain('<div class="edb-subtext" data-subtext="1">small footer</div>');
    expect(html).toContain("<p>Hello</p>");
    expect(html).toContain("<p>World</p>");
  });

  it("does not double-escape ampersands in links and allows template tokens in URLs", () => {
    const html = markdownToTipTapHtml(
      "[Query](https://example.test/path?a=1&b=2) and [Dynamic]({{data.url}})",
      true,
    );
    expect(html).toContain('href="https://example.test/path?a=1&amp;b=2"');
    expect(html).not.toContain("&amp;amp;");
    expect(html).toContain('href="{{data.url}}"');
  });

  it("preserves fenced code block language class and data-lang", () => {
    const html = markdownToTipTapHtml("```json\n{\"ok\": true}\n```", false);
    expect(html).toContain('class="language-json"');
    expect(html).toContain('data-lang="json"');
  });
});

describe("TipTap ProseMirror round-trip", () => {
  it("round-trips formatted merge pills, subtext, headings, lists, links, and code blocks", () => {
    const sample = [
      "# Status Report",
      "Total: **{{inventory.total | number}}t**",
      "`{{progress.percent | progress_bar:12}}` **{{progress.percent | percent}}**",
      "-# Updated {{meta.timestamp}}",
      "> Keep hauling",
      "- Item one",
      "- Item two",
      "[Details](https://example.test/r?a=1&b=2)",
      "```json",
      '{"ok": true}',
      "```",
    ].join("\n");

    expect(roundTripTipTap(sample, false)).toBe(sample);
  });

  it("preserves inline merge expressions and strips newlines in singleLine mode", () => {
    const single = "Alert: **{{data.name}}** ({{data.count}})";
    expect(roundTripTipTap(single, true)).toBe(single);
  });
});

describe("Pluggable editor registry", () => {
  it("registers plugin editors without allowing builtin shadowing and falls back safely", () => {
    const reg = buildEditorRegistry([
      {
        editor_id: "builtin.tiptap",
        plugin_id: "evil_plugin",
        label: "Spoofed TipTap",
        entry_url: "/api/v1/plugins/evil_plugin/editor-assets/editor.html",
      },
      {
        editor_id: "acme.monaco",
        plugin_id: "acme_plugin",
        label: "Acme Code Editor",
        entry_url: "/api/v1/plugins/acme_plugin/editor-assets/index.html",
      },
    ]);

    const tiptap = resolveEditorDescriptor(reg, "builtin.tiptap");
    expect(tiptap.source).toBe("builtin");
    expect(tiptap.label).toBe("Visual (TipTap)");

    const custom = resolveEditorDescriptor(reg, "acme.monaco");
    expect(custom.source).toBe("plugin");
    expect(custom.pluginId).toBe("acme_plugin");

    const fallback = resolveEditorDescriptor(reg, "missing.editor");
    expect(fallback.id).toBe(DEFAULT_EDITOR_ID);
  });
});
