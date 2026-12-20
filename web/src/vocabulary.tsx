import React, { createContext, useContext } from "react";

export interface StudioBranding {
  app_title: string;
  subtitle: string;
  accent_color: string;
  logo_asset: string;
}

export const DEFAULT_BRANDING: StudioBranding = {
  app_title: "Bridge Studio",
  subtitle: "Event Bridge & Automation",
  accent_color: "",
  logo_asset: "",
};

export const DEFAULT_VOCABULARY: Record<string, string> = {
  group: "Workspace",
  groups: "Workspaces",
  member: "Member",
  members: "Members",
  member_handle: "Display Handle",
  member_handle_placeholder: "e.g. alice",
  ingest_client: "Client",
  internal_host_example: "hooks.internal.local",
  publisher_example: "MyOrg Official",
};

interface VocabularyContextValue {
  branding: StudioBranding;
  vocab: Record<string, string>;
  t: (key: string, fallback?: string) => string;
}

const VocabularyContext = createContext<VocabularyContextValue>({
  branding: DEFAULT_BRANDING,
  vocab: DEFAULT_VOCABULARY,
  t: (key, fallback) => DEFAULT_VOCABULARY[key] || fallback || key,
});

export const VocabularyProvider: React.FC<{
  branding?: Partial<StudioBranding>;
  vocabulary?: Record<string, string>;
  children: React.ReactNode;
}> = ({ branding, vocabulary, children }) => {
  const mergedBranding: StudioBranding = {
    app_title: branding?.app_title || DEFAULT_BRANDING.app_title,
    subtitle: branding?.subtitle || DEFAULT_BRANDING.subtitle,
    accent_color: branding?.accent_color || DEFAULT_BRANDING.accent_color,
    logo_asset: branding?.logo_asset || DEFAULT_BRANDING.logo_asset,
  };
  const mergedVocab: Record<string, string> = {
    ...DEFAULT_VOCABULARY,
    ...(vocabulary || {}),
  };
  const t = (key: string, fallback?: string) => mergedVocab[key] || fallback || key;

  return (
    <VocabularyContext.Provider value={{ branding: mergedBranding, vocab: mergedVocab, t }}>
      {children}
    </VocabularyContext.Provider>
  );
};

export function useVocabulary(): VocabularyContextValue {
  return useContext(VocabularyContext);
}
