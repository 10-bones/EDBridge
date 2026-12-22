import React, { forwardRef, useEffect, useImperativeHandle, useRef } from "react";

export type RichFormatAction =
  | "bold"
  | "italic"
  | "underline"
  | "strike"
  | "code"
  | "codeblock"
  | "spoiler"
  | "h1"
  | "h2"
  | "h3"
  | "subtext"
  | "ul"
  | "ol"
  | "quote"
  | "hr"
  | "newline"
  | "gap"
  | "link";

export interface RichMergeEditorHandle {
  focus: () => void;
  insertSnippet: (snippet: string) => void;
  applyFormat: (action: RichFormatAction) => void;
}

interface Props {
  value: string;
  onChange: (nextMarkdown: string) => void;
  onFocus?: () => void;
  placeholder?: string;
  singleLine?: boolean;
  minHeight?: number;
  style?: React.CSSProperties;
  resolvePreview?: (expr: string) => { label: string; preview: string; missing: boolean };
}

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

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

function renderPillHtml(
  expr: string,
  resolvePreview?: (expr: string) => { label: string; preview: string; missing: boolean },
): string {
  const m = expr.match(/^\{\{\s*(.+?)\s*\}\}$/);
  const inner = (m ? m[1] : expr).trim();
  const isBlock = /^(#if|#each|\/if|\/each|else)\b/.test(inner);
  if (isBlock) {
    return `<span class="merge-pill merge-pill-block" contenteditable="false" data-expr="${escapeHtml(expr)}" title="Template control block: ${escapeHtml(expr)}"><span>${escapeHtml(inner)}</span><span class="merge-pill-x" data-remove-pill="1" title="Remove block">×</span></span>`;
  }
  const info = resolvePreview
    ? resolvePreview(expr)
    : { label: defaultLabelForExpr(expr), preview: "", missing: false };
  const cls = `merge-pill${info.missing ? " merge-pill-missing" : ""}`;
  const tip = info.missing
    ? `${expr} — missing on current trigger event`
    : info.preview
      ? `${expr} → ${info.preview}`
      : expr;
  const valHtml = info.preview
    ? `<span class="merge-pill-val">${escapeHtml(info.preview)}</span>`
    : "";
  return `<span class="${cls}" contenteditable="false" data-expr="${escapeHtml(expr)}" title="${escapeHtml(tip)}"><span class="merge-pill-name">${escapeHtml(info.label)}</span>${valHtml}<span class="merge-pill-x" data-remove-pill="1" title="Remove field">×</span></span>`;
}

function renderInlineMarkdown(
  line: string,
  resolvePreview?: (expr: string) => { label: string; preview: string; missing: boolean },
): string {
  const nonce = Math.random().toString(36).slice(2, 10);
  const tokRe = new RegExp(`\\u0000TOK_${nonce}_(\\d+)\\u0000`, "g");
  const stash: string[] = [];
  const rawExprByToken = new Map<string, string>();
  const put = (html: string, rawExpr?: string) => {
    const id = `\u0000TOK_${nonce}_${stash.length}\u0000`;
    stash.push(html);
    if (rawExpr !== undefined) rawExprByToken.set(id, rawExpr);
    return id;
  };

  // Preserve template merge expressions first so formatting regexes never touch them
  let s = line.replace(/\{\{\s*.+?\s*\}\}/g, (match) =>
    put(renderPillHtml(match, resolvePreview), match),
  );

  // Inline code
  s = s.replace(/`([^`\n]+)`/g, (_m, code) => put(`<code>${escapeHtml(code)}</code>`));

  // Escape remaining raw HTML characters
  s = escapeHtml(s);

  // Links [label](url) — decode already-escaped entities and allow {{...}} tokens in URL
  s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_m, text, escapedUrl) => {
    const restoredUrl = String(escapedUrl)
      .replace(tokRe, (tok) => rawExprByToken.get(tok) ?? "")
      .replace(/&amp;/g, "&")
      .replace(/&quot;/g, '"')
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .trim();
    const safeUrl = /^(https?:\/\/|mailto:|\{\{)/i.test(restoredUrl) ? restoredUrl : "#";
    return put(`<a href="${escapeHtml(safeUrl)}" data-raw-href="${escapeHtml(restoredUrl)}">${text}</a>`);
  });

  // Bold, underline, italic, strikethrough, spoiler
  s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/__(.+?)__/g, "<u>$1</u>");
  s = s.replace(/~~(.+?)~~/g, "<s>$1</s>");
  s = s.replace(/\|\|(.+?)\|\|/g, '<span class="edb-spoiler" data-spoiler="1">$1</span>');
  s = s.replace(/(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)/g, "<em>$1</em>");

  // Restore stashed pills/code/links with a hard iteration cap
  let prev = "";
  let iterations = 0;
  const maxIterations = Math.min(stash.length + 2, 16);
  while (prev !== s && iterations < maxIterations) {
    prev = s;
    iterations += 1;
    s = s.replace(tokRe, (_m, idx) => stash[Number(idx)] ?? "");
  }
  return s;
}

export function markdownToVisualHtml(
  md: string,
  singleLine: boolean,
  resolvePreview?: (expr: string) => { label: string; preview: string; missing: boolean },
): string {
  if (!md) return "";
  if (singleLine) {
    return renderInlineMarkdown(md.replace(/\r?\n/g, " "), resolvePreview);
  }
  const lines = md.replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
  const out: string[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    if (line.trim().startsWith("```")) {
      const lang = line.trim().slice(3).trim();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const langAttr = lang
        ? ` class="language-${escapeHtml(lang)}" data-lang="${escapeHtml(lang)}"`
        : "";
      out.push(`<pre><code${langAttr}>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
      continue;
    }

    if (line.trim() === "---") {
      out.push("<hr>");
      i += 1;
      continue;
    }

    if (line.startsWith("### ")) {
      out.push(`<h3>${renderInlineMarkdown(line.slice(4), resolvePreview)}</h3>`);
      i += 1;
      continue;
    }
    if (line.startsWith("## ")) {
      out.push(`<h2>${renderInlineMarkdown(line.slice(3), resolvePreview)}</h2>`);
      i += 1;
      continue;
    }
    if (line.startsWith("# ")) {
      out.push(`<h1>${renderInlineMarkdown(line.slice(2), resolvePreview)}</h1>`);
      i += 1;
      continue;
    }
    if (line.startsWith("-# ")) {
      out.push(
        `<div class="edb-subtext" data-subtext="1">${renderInlineMarkdown(line.slice(3), resolvePreview)}</div>`,
      );
      i += 1;
      continue;
    }
    if (line.startsWith("> ")) {
      out.push(`<blockquote>${renderInlineMarkdown(line.slice(2), resolvePreview)}</blockquote>`);
      i += 1;
      continue;
    }

    // Bullet list
    if (/^[-*]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^[-*]\s+/, ""), resolvePreview)}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\d+\.\s+/, ""), resolvePreview)}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    if (line === "") {
      out.push("<div><br></div>");
      i += 1;
      continue;
    }

    out.push(`<div>${renderInlineMarkdown(line, resolvePreview)}</div>`);
    i += 1;
  }

  return out.join("");
}

function serializeInline(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) {
    return (node.textContent || "").replace(/\u00a0/g, " ").replace(/\u200b/g, "");
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return "";
  const el = node as HTMLElement;
  if (el.dataset.expr) {
    return el.dataset.expr;
  }
  const tag = el.tagName.toLowerCase();
  if (tag === "br") return "\n";
  if (tag === "hr") return "---";
  const inner = Array.from(el.childNodes).map(serializeInline).join("");
  if (tag === "strong" || tag === "b") return inner ? `**${inner}**` : "";
  if (tag === "em" || tag === "i") return inner ? `*${inner}*` : "";
  if (tag === "u") return inner ? `__${inner}__` : "";
  if (tag === "s" || tag === "del" || tag === "strike") return inner ? `~~${inner}~~` : "";
  if (tag === "code") return inner ? `\`${inner}\`` : "";
  if (el.dataset.spoiler === "1") return inner ? `||${inner}||` : "";
  if (tag === "a") {
    const href = el.dataset.rawHref || el.getAttribute("href") || "https://";
    return `[${inner || "link"}](${href})`;
  }
  return inner;
}

const BLOCK_TAGS = new Set(["div", "p", "h1", "h2", "h3", "blockquote", "ul", "ol", "pre", "hr"]);

function collectBlockLines(container: Node, lines: string[]): void {
  const children = Array.from(container.childNodes);
  let inlineBuf = "";

  const flushInline = () => {
    if (inlineBuf) {
      lines.push(inlineBuf);
      inlineBuf = "";
    }
  };

  for (const child of children) {
    if (child.nodeType === Node.TEXT_NODE) {
      inlineBuf += (child.textContent || "").replace(/\u00a0/g, " ").replace(/\u200b/g, "");
      continue;
    }
    if (child.nodeType !== Node.ELEMENT_NODE) continue;
    const el = child as HTMLElement;
    if (el.dataset.expr) {
      inlineBuf += el.dataset.expr;
      continue;
    }
    const tag = el.tagName.toLowerCase();

    if (tag === "br") {
      lines.push(inlineBuf);
      inlineBuf = "";
      continue;
    }

    if (!BLOCK_TAGS.has(tag)) {
      inlineBuf += serializeInline(el);
      continue;
    }

    flushInline();

    if (tag === "hr") {
      lines.push("---");
    } else if (tag === "pre") {
      const codeEl = el.querySelector("code");
      const lang =
        codeEl?.getAttribute("data-lang") ||
        (codeEl?.className.match(/language-([^\s]+)/)?.[1] ?? "");
      const text = (el.textContent || "").replace(/\r\n/g, "\n").replace(/\u200b/g, "").replace(/\n$/, "");
      lines.push("```" + lang + "\n" + text + "\n```");
    } else if (tag === "h1") {
      lines.push(`# ${Array.from(el.childNodes).map(serializeInline).join("").trim()}`);
    } else if (tag === "h2") {
      lines.push(`## ${Array.from(el.childNodes).map(serializeInline).join("").trim()}`);
    } else if (tag === "h3") {
      lines.push(`### ${Array.from(el.childNodes).map(serializeInline).join("").trim()}`);
    } else if (tag === "blockquote") {
      const txt = Array.from(el.childNodes).map(serializeInline).join("").trim();
      for (const l of txt.split("\n")) lines.push(`> ${l}`);
    } else if (tag === "ul") {
      for (const li of Array.from(el.children)) {
        lines.push(`- ${Array.from(li.childNodes).map(serializeInline).join("").trim()}`);
      }
    } else if (tag === "ol") {
      Array.from(el.children).forEach((li, idx) => {
        lines.push(`${idx + 1}. ${Array.from(li.childNodes).map(serializeInline).join("").trim()}`);
      });
    } else if (el.dataset.subtext === "1") {
      lines.push(`-# ${Array.from(el.childNodes).map(serializeInline).join("").trim()}`);
    } else {
      // div or p (may contain nested divs/ps after Enter or multi-line paste)
      if (el.childNodes.length === 1 && el.firstChild?.nodeName.toLowerCase() === "br") {
        lines.push("");
      } else {
        const hasNestedBlock = Array.from(el.childNodes).some(
          (n) =>
            n.nodeType === Node.ELEMENT_NODE &&
            !(n as HTMLElement).dataset.expr &&
            BLOCK_TAGS.has((n as HTMLElement).tagName.toLowerCase()),
        );
        if (hasNestedBlock) {
          collectBlockLines(el, lines);
        } else {
          const inner = Array.from(el.childNodes).map(serializeInline).join("");
          lines.push(inner.replace(/\n$/, ""));
        }
      }
    }
  }
  flushInline();
}

export function visualDomToMarkdown(root: HTMLElement, singleLine: boolean): string {
  if (singleLine) {
    return Array.from(root.childNodes)
      .map(serializeInline)
      .join("")
      .replace(/\r?\n/g, " ");
  }

  const lines: string[] = [];
  collectBlockLines(root, lines);
  return lines.join("\n");
}

export const RichMergeEditor = forwardRef<RichMergeEditorHandle, Props>(
  ({ value, onChange, onFocus, placeholder, singleLine = false, minHeight = 130, style, resolvePreview }, ref) => {
    const editorRef = useRef<HTMLDivElement | null>(null);
    const lastMdRef = useRef<string>("\u0000INIT");
    const savedRangeRef = useRef<Range | null>(null);

    const saveSelection = () => {
      const el = editorRef.current;
      const sel = window.getSelection();
      if (!el || !sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);
      if (el.contains(range.commonAncestorContainer)) {
        savedRangeRef.current = range.cloneRange();
      }
    };

    const restoreSelection = () => {
      const el = editorRef.current;
      if (!el) return;
      el.focus();
      const sel = window.getSelection();
      if (!sel) return;
      if (savedRangeRef.current && el.contains(savedRangeRef.current.commonAncestorContainer)) {
        sel.removeAllRanges();
        sel.addRange(savedRangeRef.current);
      } else {
        const range = document.createRange();
        range.selectNodeContents(el);
        range.collapse(false);
        sel.removeAllRanges();
        sel.addRange(range);
      }
    };

    const emitChange = () => {
      const el = editorRef.current;
      if (!el) return;
      const md = visualDomToMarkdown(el, singleLine);
      lastMdRef.current = md;
      onChange(md);
    };

    // Sync external value changes into the rich DOM without breaking cursor on user typing
    useEffect(() => {
      const el = editorRef.current;
      if (!el) return;
      if (value !== lastMdRef.current) {
        el.innerHTML = markdownToVisualHtml(value, singleLine, resolvePreview);
        lastMdRef.current = value;
      }
    }, [value, singleLine, resolvePreview]);

    // Refresh pill live values & missing status in-place when trigger event/sample changes
    useEffect(() => {
      const el = editorRef.current;
      if (!el || !resolvePreview) return;
      const pills = el.querySelectorAll<HTMLElement>(".merge-pill[data-expr]");
      pills.forEach((pill) => {
        if (pill.classList.contains("merge-pill-block")) return;
        const expr = pill.dataset.expr || "";
        const info = resolvePreview(expr);
        pill.classList.toggle("merge-pill-missing", info.missing);
        pill.title = info.missing
          ? `${expr} — missing on current trigger event`
          : info.preview
            ? `${expr} → ${info.preview}`
            : expr;
        const nameEl = pill.querySelector(".merge-pill-name");
        if (nameEl) nameEl.textContent = info.label;
        let valEl = pill.querySelector(".merge-pill-val");
        const removeEl = pill.querySelector(".merge-pill-x");
        if (info.preview) {
          if (!valEl) {
            valEl = document.createElement("span");
            valEl.className = "merge-pill-val";
            if (removeEl) pill.insertBefore(valEl, removeEl);
            else pill.appendChild(valEl);
          }
          valEl.textContent = info.preview;
        } else if (valEl) {
          valEl.remove();
        }
      });
    }, [resolvePreview]);

    useImperativeHandle(ref, () => ({
      focus: () => editorRef.current?.focus(),
      insertSnippet: (snippet: string) => {
        const el = editorRef.current;
        if (!el) return;
        restoreSelection();
        const sel = window.getSelection();
        if (!sel || sel.rangeCount === 0) return;
        const range = sel.getRangeAt(0);
        range.deleteContents();

        const normalized = snippet.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
        const html = singleLine
          ? renderInlineMarkdown(normalized.replace(/\n/g, " "), resolvePreview)
          : normalized.includes("\n")
            ? normalized
                .split("\n")
                .map((line) => renderInlineMarkdown(line, resolvePreview))
                .join("<br>")
            : renderInlineMarkdown(normalized, resolvePreview);
        const temp = document.createElement("div");
        temp.innerHTML = html;
        const frag = document.createDocumentFragment();
        let lastNode: Node | null = null;
        while (temp.firstChild) {
          lastNode = frag.appendChild(temp.firstChild);
        }
        // Append a trailing zero-width-free space after a pill so the caret lands cleanly outside it
        if (lastNode instanceof HTMLElement && lastNode.classList.contains("merge-pill")) {
          const sp = document.createTextNode(" ");
          lastNode = frag.appendChild(sp);
        }
        range.insertNode(frag);
        if (lastNode) {
          const nextRange = document.createRange();
          nextRange.setStartAfter(lastNode);
          nextRange.collapse(true);
          sel.removeAllRanges();
          sel.addRange(nextRange);
          savedRangeRef.current = nextRange.cloneRange();
        }
        emitChange();
      },
      applyFormat: (action: RichFormatAction) => {
        const el = editorRef.current;
        if (!el) return;
        restoreSelection();
        const sel = window.getSelection();
        if (!sel || sel.rangeCount === 0) return;

        if (action === "bold") document.execCommand("bold");
        else if (action === "italic") document.execCommand("italic");
        else if (action === "underline") document.execCommand("underline");
        else if (action === "strike") document.execCommand("strikeThrough");
        else if (action === "ul" && !singleLine) document.execCommand("insertUnorderedList");
        else if (action === "ol" && !singleLine) document.execCommand("insertOrderedList");
        else if (action === "h1" && !singleLine) document.execCommand("formatBlock", false, "H1");
        else if (action === "h2" && !singleLine) document.execCommand("formatBlock", false, "H2");
        else if (action === "h3" && !singleLine) document.execCommand("formatBlock", false, "H3");
        else if (action === "quote" && !singleLine) document.execCommand("formatBlock", false, "BLOCKQUOTE");
        else if (action === "hr" && !singleLine) document.execCommand("insertHorizontalRule");
        else if (action === "newline" && !singleLine) document.execCommand("insertLineBreak");
        else if (action === "gap" && !singleLine) {
          document.execCommand("insertLineBreak");
          document.execCommand("insertLineBreak");
        } else if (action === "code") {
          const txt = sel.toString() || "code";
          document.execCommand("insertHTML", false, `<code>${escapeHtml(txt)}</code>\u200b`);
        } else if (action === "codeblock" && !singleLine) {
          const txt = sel.toString() || "code";
          document.execCommand("insertHTML", false, `<pre><code>${escapeHtml(txt)}</code></pre><div><br></div>`);
        } else if (action === "spoiler") {
          const txt = sel.toString() || "spoiler";
          document.execCommand(
            "insertHTML",
            false,
            `<span class="edb-spoiler" data-spoiler="1">${escapeHtml(txt)}</span>\u200b`,
          );
        } else if (action === "subtext" && !singleLine) {
          const txt = sel.toString() || "subtext";
          document.execCommand(
            "insertHTML",
            false,
            `<div class="edb-subtext" data-subtext="1">${escapeHtml(txt)}</div>`,
          );
        } else if (action === "link") {
          const txt = sel.toString() || "label";
          const url = window.prompt("Link URL:", "https://");
          if (url) {
            const trimmed = url.trim();
            const safeUrl = /^https?:\/\/|^mailto:/i.test(trimmed) ? trimmed : "#";
            document.execCommand(
              "insertHTML",
              false,
              `<a href="${escapeHtml(safeUrl)}" data-raw-href="${escapeHtml(safeUrl)}">${escapeHtml(txt)}</a>\u200b`,
            );
          }
        }
        saveSelection();
        emitChange();
      },
    }));

    return (
      <div
        ref={editorRef}
        className={`rich-merge-editor${singleLine ? " single-line" : ""}`}
        contentEditable
        suppressContentEditableWarning
        data-placeholder={placeholder || ""}
        style={{ minHeight: singleLine ? undefined : minHeight, ...style }}
        onFocus={() => {
          onFocus?.();
          saveSelection();
        }}
        onBlur={saveSelection}
        onMouseDown={(e) => {
          const target = e.target as HTMLElement | null;
          const btn = target?.closest("[data-remove-pill]");
          if (btn) {
            e.preventDefault();
            e.stopPropagation();
            const pill = btn.closest(".merge-pill");
            if (pill) {
              pill.remove();
              editorRef.current?.focus();
              saveSelection();
              emitChange();
            }
          }
        }}
        onKeyUp={saveSelection}
        onMouseUp={saveSelection}
        onInput={emitChange}
        onKeyDown={(e) => {
          if (singleLine && e.key === "Enter") {
            e.preventDefault();
            return;
          }
          if ((e.ctrlKey || e.metaKey) && !e.altKey) {
            const k = e.key.toLowerCase();
            if (k === "b" || k === "i" || k === "u" || k === "e") {
              e.preventDefault();
              if (k === "b") document.execCommand("bold");
              else if (k === "i") document.execCommand("italic");
              else if (k === "u") document.execCommand("underline");
              else if (k === "e") {
                const sel = window.getSelection();
                const txt = sel?.toString() || "code";
                document.execCommand("insertHTML", false, `<code>${escapeHtml(txt)}</code>\u200b`);
              }
              emitChange();
            }
          }
        }}
        onPaste={(e) => {
          e.preventDefault();
          const text = e.clipboardData.getData("text/plain");
          document.execCommand("insertText", false, singleLine ? text.replace(/\r?\n/g, " ") : text);
          emitChange();
        }}
      />
    );
  },
);

RichMergeEditor.displayName = "RichMergeEditor";
