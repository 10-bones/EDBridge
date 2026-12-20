import React, { forwardRef, Suspense } from "react";
import { MarkdownSourceAdapter } from "./MarkdownSourceAdapter";
import type { EditorAdapterProps, EditorHandle, EditorPluginDescriptor } from "./types";

interface ErrorBoundaryProps {
  editorKey: string;
  fallback: React.ReactNode;
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

class EditorErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps): void {
    if (prevProps.editorKey !== this.props.editorKey && this.state.hasError) {
      this.setState({ hasError: false });
    }
  }

  render() {
    if (this.state.hasError) {
      return this.props.fallback;
    }
    return this.props.children;
  }
}

interface PluggableEditorProps extends EditorAdapterProps {
  descriptor: EditorPluginDescriptor;
}

/**
 * Unified slot editor host: renders the active editor plugin (built-in or third-party)
 * with lazy Suspense loading and an automatic Markdown fallback boundary on failure.
 */
export const PluggableEditor = forwardRef<EditorHandle, PluggableEditorProps>(
  function PluggableEditor({ descriptor, ...props }, ref) {
    const effectiveDescriptor =
      props.singleLine && !descriptor.supportsSingleLine
        ? null
        : descriptor;

    if (!effectiveDescriptor) {
      return <MarkdownSourceAdapter ref={ref} {...props} />;
    }

    const Adapter = effectiveDescriptor.component;
    const fallbackNode = <MarkdownSourceAdapter ref={ref} {...props} />;

    return (
      <EditorErrorBoundary editorKey={effectiveDescriptor.id} fallback={fallbackNode}>
        <Suspense fallback={fallbackNode}>
          <Adapter
            key={effectiveDescriptor.id}
            ref={ref}
            {...props}
            pluginMeta={effectiveDescriptor.pluginMeta}
          />
        </Suspense>
      </EditorErrorBoundary>
    );
  },
);
