import React, { forwardRef } from "react";
import { RichMergeEditor } from "../components/RichMergeEditor";
import type { EditorAdapterProps, EditorHandle } from "./types";

/**
 * Built-in lightweight visual editor adapter wrapping RichMergeEditor.
 */
export const BuiltinRichAdapter = forwardRef<EditorHandle, EditorAdapterProps>(
  function BuiltinRichAdapter(props, ref) {
    return (
      <RichMergeEditor
        ref={ref}
        value={props.value}
        onChange={props.onChange}
        onFocus={props.onFocus}
        placeholder={props.placeholder}
        singleLine={props.singleLine}
        minHeight={props.minHeight}
        style={props.style}
        resolvePreview={props.resolvePreview}
      />
    );
  },
);
