import React, { forwardRef, useImperativeHandle, useRef } from "react";
import type { EditorAdapterProps, EditorFormatAction, EditorHandle } from "./types";

/**
 * Built-in plain CommonMark + {{merge_field}} source editor adapter.
 * Implements the unified EditorHandle contract for both single-line and multiline slots.
 */
export const MarkdownSourceAdapter = forwardRef<EditorHandle, EditorAdapterProps>(
  function MarkdownSourceAdapter(
    { value, onChange, onFocus, placeholder, singleLine = false, minHeight = 130, style },
    ref,
  ) {
    const inputRef = useRef<HTMLInputElement | null>(null);
    const areaRef = useRef<HTMLTextAreaElement | null>(null);
    const selRef = useRef<{ start: number; end: number }>({
      start: value.length,
      end: value.length,
    });
    const valueRef = useRef<string>(value);
    valueRef.current = value;

    const getEl = (): HTMLInputElement | HTMLTextAreaElement | null =>
      singleLine ? inputRef.current : areaRef.current;

    const trackSelection = (el: HTMLInputElement | HTMLTextAreaElement) => {
      selRef.current = {
        start: el.selectionStart ?? el.value.length,
        end: el.selectionEnd ?? el.value.length,
      };
    };

    const applyTransform = (
      transform: (
        text: string,
        start: number,
        end: number,
      ) => { next: string; selStart: number; selEnd: number },
    ) => {
      const el = getEl();
      const cur = valueRef.current;
      const start =
        el && document.activeElement === el
          ? (el.selectionStart ?? cur.length)
          : Math.min(selRef.current.start, cur.length);
      const end =
        el && document.activeElement === el
          ? (el.selectionEnd ?? start)
          : Math.min(selRef.current.end, cur.length);
      const { next, selStart, selEnd } = transform(cur, start, end);
      selRef.current = { start: selStart, end: selEnd };
      valueRef.current = next;
      onChange(next);
      requestAnimationFrame(() => {
        const target = getEl();
        if (target) {
          target.focus();
          target.setSelectionRange(selStart, selEnd);
        }
      });
    };

    const wrapSelection = (before: string, after: string, fallback: string) => {
      applyTransform((text, start, end) => {
        const selected = text.slice(start, end) || fallback;
        const next = text.slice(0, start) + before + selected + after + text.slice(end);
        return {
          next,
          selStart: start + before.length,
          selEnd: start + before.length + selected.length,
        };
      });
    };

    const prefixLines = (prefix: string, numbered = false) => {
      if (singleLine) {
        wrapSelection(prefix, "", "item");
        return;
      }
      applyTransform((text, start, end) => {
        const lineStart = text.lastIndexOf("\n", Math.max(0, start - 1)) + 1;
        const rawEnd = text.indexOf("\n", end);
        const lineEnd = rawEnd === -1 ? text.length : rawEnd;
        const block = text.slice(lineStart, lineEnd);
        const lines = (block || "item").split("\n");
        const updated = lines
          .map((l, i) => (numbered ? `${i + 1}. ${l}` : `${prefix}${l}`))
          .join("\n");
        return {
          next: text.slice(0, lineStart) + updated + text.slice(lineEnd),
          selStart: lineStart,
          selEnd: lineStart + updated.length,
        };
      });
    };

    const insertSnippet = (snippet: string) => {
      const clean = singleLine ? snippet.replace(/\r?\n/g, " ") : snippet;
      applyTransform((text, start, end) => ({
        next: text.slice(0, start) + clean + text.slice(end),
        selStart: start + clean.length,
        selEnd: start + clean.length,
      }));
    };

    const applyFormat = (action: EditorFormatAction) => {
      switch (action) {
        case "bold":
          wrapSelection("**", "**", "bold");
          break;
        case "italic":
          wrapSelection("*", "*", "italic");
          break;
        case "underline":
          wrapSelection("__", "__", "underline");
          break;
        case "strike":
          wrapSelection("~~", "~~", "strike");
          break;
        case "code":
          wrapSelection("`", "`", "code");
          break;
        case "codeblock":
          if (singleLine) wrapSelection("`", "`", "code");
          else wrapSelection("\n```\n", "\n```\n", "code");
          break;
        case "spoiler":
          wrapSelection("||", "||", "spoiler");
          break;
        case "h1":
          if (!singleLine) prefixLines("# ");
          break;
        case "h2":
          if (!singleLine) prefixLines("## ");
          break;
        case "h3":
          if (!singleLine) prefixLines("### ");
          break;
        case "subtext":
          if (!singleLine) prefixLines("-# ");
          break;
        case "ul":
          if (!singleLine) prefixLines("- ");
          break;
        case "ol":
          if (!singleLine) prefixLines("1. ", true);
          break;
        case "quote":
          if (!singleLine) prefixLines("> ");
          break;
        case "hr":
          if (!singleLine) insertSnippet("\n---\n");
          break;
        case "newline":
          if (!singleLine) insertSnippet("\n");
          break;
        case "gap":
          if (!singleLine) insertSnippet("\n\n");
          break;
        case "link":
          wrapSelection("[", "](https://)", "label");
          break;
      }
    };

    useImperativeHandle(ref, () => ({
      focus: () => getEl()?.focus(),
      insertSnippet,
      applyFormat,
    }));

    const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement | HTMLTextAreaElement>) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const k = e.key.toLowerCase();
        if (k === "b") {
          e.preventDefault();
          applyFormat("bold");
        } else if (k === "i") {
          e.preventDefault();
          applyFormat("italic");
        } else if (k === "u") {
          e.preventDefault();
          applyFormat("underline");
        } else if (k === "e") {
          e.preventDefault();
          applyFormat("code");
        }
      }
    };

    if (singleLine) {
      return (
        <input
          ref={inputRef}
          type="text"
          value={value}
          placeholder={placeholder}
          style={style}
          onChange={(e) => {
            trackSelection(e.target);
            onChange(e.target.value);
          }}
          onFocus={(e) => {
            trackSelection(e.target);
            onFocus?.();
          }}
          onClick={(e) => trackSelection(e.currentTarget)}
          onKeyDown={handleKeyDown}
          onKeyUp={(e) => trackSelection(e.currentTarget)}
          onSelect={(e) => trackSelection(e.currentTarget)}
        />
      );
    }

    return (
      <textarea
        ref={areaRef}
        rows={minHeight >= 110 ? 6 : 3}
        style={{ minHeight, ...style }}
        value={value}
        placeholder={placeholder}
        onChange={(e) => {
          trackSelection(e.target);
          onChange(e.target.value);
        }}
        onFocus={(e) => {
          trackSelection(e.target);
          onFocus?.();
        }}
        onClick={(e) => trackSelection(e.currentTarget)}
        onKeyDown={handleKeyDown}
        onKeyUp={(e) => trackSelection(e.currentTarget)}
        onSelect={(e) => trackSelection(e.currentTarget)}
      />
    );
  },
);
