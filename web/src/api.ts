export async function api<T = any>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(opts.headers as Record<string, string> | undefined),
  };
  const token = localStorage.getItem("edbridge_api_token");
  if (token && !headers["Authorization"]) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const res = await fetch(path, { ...opts, headers, credentials: "same-origin" });
  const text = await res.text();
  let data: any;
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  return data as T;
}

export async function apiBlob(
  path: string,
  opts: RequestInit = {},
): Promise<{ blob: Blob; filename: string }> {
  const headers: Record<string, string> = {
    ...(opts.headers as Record<string, string> | undefined),
  };
  const token = localStorage.getItem("edbridge_api_token");
  if (token && !headers["Authorization"]) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  const res = await fetch(path, { ...opts, headers, credentials: "same-origin" });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const data = JSON.parse(await res.text());
      if (data?.error) msg = data.error;
    } catch {
      // ignore non-JSON error body
    }
    const err = new Error(msg) as Error & { status?: number };
    err.status = res.status;
    throw err;
  }
  const disp = res.headers?.get?.("Content-Disposition") || "";
  const m = disp.match(/filename="([^"]+)"/i);
  const blob = await res.blob();
  return { blob, filename: m?.[1] || "" };
}

export interface CampaignMembership {
  campaign_id: string;
  permissions: string[];
  allowed_targets: string[] | null;
  allowed_destinations: string[] | null;
}

export interface AuthUser {
  user_id: string;
  username: string;
  role: "admin" | "operator" | "member" | "commander";
  display_handle?: string;
  cmdr_name?: string;
  target_id?: string;
  disabled?: boolean;
  memberships?: Record<string, CampaignMembership>;
}

export interface StudioTabSpec {
  pack_id?: string;
  plugin_id: string;
  tab_id: string;
  label: string;
  icon: string;
  component?: string;
  entry_asset?: string;
  entry_url?: string;
  description?: string;
}

export interface PackCompanionSummary {
  companion_id: string;
  name: string;
  description: string;
  target_host: string;
  target_host_versions: string;
  platforms: string[];
  source_dir: string;
  package_format: string;
  ingestor_target_type: string;
  protocol: string;
  install_steps: string[];
  download_url: string;
  config_url: string;
  filename: string;
  sha256: string;
}

export interface PackArtifactSummary {
  artifact_id: string;
  kind: string;
  name: string;
  description: string;
  allowed_hosts: string[];
  consumed_by_plugin: string;
}

export interface BridgePackSummary {
  pack_id: string;
  name: string;
  version: string;
  min_core_version?: string;
  api_version: string;
  description: string;
  author: string;
  license: string;
  homepage: string;
  tags: string[];
  source: string;
  tree_sha256: string;
  signature_status: string;
  signature_detail: string;
  rollback_available?: boolean;
  rollback_version?: string | null;
  rollback_saved_at?: string | null;
  plugins: Array<{ plugin_id: string; isolation: string; enabled_by_default: boolean }>;
  studio_tabs: Array<{ tab_id: string; label: string; entry_asset: string }>;
  studio_editors: Array<{ editor_id: string; label: string }>;
  companions: PackCompanionSummary[];
  artifacts: PackArtifactSummary[];
  event_schemas: Record<string, string>;
  recipes: Array<{ recipe_id: string; name: string; description: string; file: string }>;
  overrides: {
    priority: number;
    branding: Record<string, string>;
    vocabulary: Record<string, string>;
  };
}

export interface PackInspectReport {
  ok: boolean;
  pack_id: string;
  name?: string;
  version: string;
  min_core_version?: string;
  core_version?: string;
  core_compatible?: boolean;
  description?: string;
  author?: string;
  tree_sha256: string;
  signature_status: string;
  signature_detail: string;
  errors: string[];
  warnings: string[];
  plugins_checked: string[];
  companions_checked: Array<{ companion_id: string; filename: string; sha256: string }>;
  skills?: string[];
  recipes?: Array<{ recipe_id: string; name: string; description: string }>;
  already_installed?: boolean;
  installed_source?: string | null;
  trust_mode?: string;
  source_url?: string;
  archive_sha256?: string;
}

export interface PackCatalogEntry {
  pack_id: string;
  name: string;
  version: string;
  description: string;
  author: string;
  license: string;
  min_core_version: string;
  homepage: string;
  tags: string[];
  download_url: string;
  sha256: string;
  publisher: string;
  key_id: string;
  plugins: string[];
  companions: string[];
  publisher_trusted?: boolean;
  already_installed?: boolean;
  installed_version?: string | null;
  installed_source?: string | null;
  update_available?: boolean;
  core_version?: string;
  core_compatible?: boolean;
  core_compatibility_error?: string;
}

export interface PackUpdateItem {
  pack_id: string;
  name: string;
  installed_version: string;
  latest_version: string | null;
  min_core_version?: string;
  core_compatible?: boolean;
  update_available: boolean;
  source: string;
  can_auto_update: boolean;
  download_url: string;
  sha256: string;
  catalog_url: string;
  catalog_signature_status: string;
  publisher_trusted: boolean;
}

export interface CoreUpdateInfo {
  current_version: string;
  latest_version: string | null;
  tag_name: string;
  update_available: boolean;
  release_url: string;
  release_name: string;
  published_at: string;
  checked_url: string;
  error: string | null;
}

export interface UpdateStatusResponse {
  ok: boolean;
  enabled: boolean;
  interval_hours: number;
  core_release_check_url: string;
  pack_catalog_urls: string[];
  last_checked_at: string | null;
  source: string;
  core: CoreUpdateInfo;
  packs: PackUpdateItem[];
  core_update_available: boolean;
  pack_updates_available: number;
  total_updates_available: number;
  warnings: string[];
}

export interface PackBatchInstallResponse {
  ok: boolean;
  installed_count: number;
  failed_count: number;
  trusted_official_key: boolean;
  trusted_official_key_added: boolean;
  results: Array<{
    ok: boolean;
    pack_id: string;
    version?: string;
    signature_status?: string;
    source_url: string;
    error?: string;
  }>;
  packs: BridgePackSummary[];
  packs_onboarding_dismissed: boolean;
  packs_onboarding_needed: boolean;
}

export interface PackCatalogResponse {
  ok: boolean;
  catalog_url: string;
  resolved_url: string;
  api_version: string;
  catalog_name: string;
  description: string;
  maintainer: string;
  homepage: string;
  updated_at: string;
  public_key_url: string;
  signature_status: string;
  signature_detail: string;
  trust_mode?: string;
  packs: PackCatalogEntry[];
}

export interface PackRecipePreview {
  pack_id: string;
  recipe_id: string;
  name: string;
  description: string;
  file: string;
  templates: Record<string, Record<string, any>>;
  routes: Record<string, Record<string, any>>;
  targets: Record<string, Record<string, any>>;
  conflicts: {
    templates: string[];
    routes: string[];
    targets: string[];
  };
}

export interface StudioSetupField {
  plugin_id: string;
  key: string;
  label: string;
  secret?: boolean;
  placeholder?: string;
  help_text?: string;
}

export interface PackSetupField extends StudioSetupField {
  plugin_name: string;
  source: "pack" | "core";
  pack_id: string;
  already_configured: boolean;
}

export interface PackSetupRecipeItem {
  pack_id: string;
  pack_name: string;
  recipe_id: string;
  name: string;
  description: string;
  templates: string[];
  routes: string[];
  targets: string[];
  conflicts: {
    templates: string[];
    routes: string[];
    targets: string[];
  };
  already_imported: boolean;
  needs_destination: boolean;
}

export interface PackSetupCompanionItem extends PackCompanionSummary {
  pack_id: string;
  pack_name: string;
  ingest_ready: boolean;
}

export interface PackSetupContextResponse {
  packs: BridgePackSummary[];
  setup_fields: PackSetupField[];
  recipes: PackSetupRecipeItem[];
  companions: PackSetupCompanionItem[];
  post_setup_hints: string[];
  existing_destinations: string[];
  existing_targets: string[];
  existing_templates: string[];
  existing_routes: string[];
}

export interface PackSetupApplyResponse {
  ok: boolean;
  env_keys_updated: string[];
  destinations_updated: string[];
  targets_updated: string[];
  recipes_applied: Array<{
    pack_id: string;
    recipe_id: string;
    templates: string[];
    targets: string[];
    routes: string[];
  }>;
  recipes_skipped: Array<{
    pack_id: string;
    recipe_id: string;
    templates: string[];
    targets: string[];
    routes: string[];
  }>;
  effective_destination_id: string | null;
  context: PackSetupContextResponse;
}

export interface StudioTargetAction {
  plugin_id: string;
  target_type: string;
  action: string;
  label: string;
  apply_field?: string;
  response_key?: string;
  not_found_message?: string;
}

export interface StudioTemplatePreset {
  plugin_id: string;
  preset_id: string;
  label: string;
  description?: string;
  template: Partial<ReportTemplate>;
}

export interface StudioSampleReplaySpec {
  plugin_id: string;
  action: string;
  label: string;
  default_payload?: Record<string, any>;
}

export interface AiPreset {
  provider: "ollama" | "openai_compatible" | "openai" | "gemini" | "anthropic";
  label: string;
  kind: "local" | "account" | "local_or_account";
  default_base_url: string;
  default_model: string;
  requires_api_key: boolean;
  api_key_env_hint: string;
  description: string;
}

export interface AiSkillSummary {
  skill_id: string;
  name: string;
  description: string;
  tags: string[];
  required_tools: string[];
  min_role: string;
  source_kind: "builtin" | "pack" | "plugin";
  source_id: string;
  trust_status: string;
  sha256: string;
  enabled: boolean;
  instructions?: string;
}

export interface AiRejectedSkill {
  skill_id: string;
  source_kind: "pack" | "plugin";
  source_id: string;
  trust_status: string;
  reason: string;
}

export interface AiSkillsResponse {
  skill_trust_mode: "verified" | "all_enabled";
  skills: AiSkillSummary[];
  rejected?: AiRejectedSkill[];
}

export interface AiStatus {
  enabled: boolean;
  active: boolean;
  provider: "ollama" | "openai_compatible" | "openai" | "gemini" | "anthropic";
  model: string;
  base_url: string;
  configured_base_url: string;
  has_api_key: boolean;
  mode: "disabled" | "assistant" | "orchestrator_confirm" | "orchestrator_auto";
  allowed_actions: string[];
  temperature: number;
  max_tokens: number;
  timeout_seconds: number;
  max_tool_rounds: number;
  max_auto_skills: number;
  skill_trust_mode: "verified" | "all_enabled";
  disabled_skills: string[];
  allow_local_endpoint: boolean;
  system_prompt: string;
  pending_proposals: number;
  skills_count: number;
  builtin_skills_count: number;
  external_skills_count: number;
  rejected_skills_count: number;
  presets: AiPreset[];
  action_catalog: Record<string, { label: string; required_role: string; description: string }>;
  tools: { name: string; description: string; mutating: boolean; required_role: string }[];
}

export interface AiProposal {
  proposal_id: string;
  tool_name: string;
  arguments: Record<string, any>;
  reason: string;
  required_role: string;
  created_by: string;
  created_at: string;
  expires_at: string;
  status: "pending" | "executed" | "rejected" | "failed" | "expired";
  result?: Record<string, any> | null;
  error?: string | null;
}

export interface AiChatResponse {
  ok: boolean;
  reply: string;
  provider: string;
  model: string;
  mode: string;
  tool_trace: { tool: string; arguments: Record<string, any>; status: string; summary: string }[];
  proposals: AiProposal[];
  matched_skills?: string[];
  usage?: Record<string, number>;
}

export interface StudioUiCatalog {
  tabs: StudioTabSpec[];
  setup_fields: StudioSetupField[];
  target_actions: StudioTargetAction[];
  template_presets: StudioTemplatePreset[];
  sample_replays: StudioSampleReplaySpec[];
  post_setup_hints: string[];
  branding?: Record<string, string>;
  vocabulary?: Record<string, string>;
  packs?: BridgePackSummary[];
  ai?: { enabled: boolean; active: boolean; provider: string; model: string; mode: string };
}

export interface AuthStatus {
  auth_mode: "local" | "remote";
  auth_source?: "session" | "proxy" | "api_token" | "local" | null;
  needs_setup: boolean;
  has_admin: boolean;
  authenticated: boolean;
  user: AuthUser | null;
  setup_fields?: StudioSetupField[];
  post_setup_hints?: string[];
  branding?: Record<string, string>;
  vocabulary?: Record<string, string>;
  packs_count?: number;
  packs_onboarding_dismissed?: boolean;
  packs_onboarding_needed?: boolean;
}

export function hasPerm(user: AuthUser | null | undefined, perm: string, campaignId?: string | null): boolean {
  if (!user) return false;
  if (user.role === "admin") return true;
  const mems = user.memberships || {};
  if (campaignId) {
    return Boolean(mems[campaignId]?.permissions?.includes(perm));
  }
  return Object.values(mems).some((m) => m.permissions?.includes(perm));
}

export const CATEGORY_LABELS: Record<string, string> = {
  messaging: "Messaging",
  personal_device: "Personal Device",
  sms: "SMS",
  email: "Email",
  social_media: "Social Media",
  automation: "Automation / Data",
};

export interface MessageMedia {
  url: string;
  alt_text?: string;
  kind?: "image" | "video" | "file";
}

export interface MessageAction {
  label: string;
  action: "trigger_route" | "fire_timer" | "link";
  ref: string;
  style: "primary" | "secondary" | "success" | "danger" | "link";
}

export interface DiscordAppConfig {
  enabled: boolean;
  mode: "gateway" | "http";
  application_id: string;
  public_key: string;
  bot_token: string;
  api_base_url: string;
  guild_ids: string[];
  admin_role_ids: string[];
  role_routes: Record<string, string[]>;
  allow_all_routes_for_roles: boolean;
  register_commands_on_start: boolean;
  command_name: string;
}

export interface DiscordAppStatusResponse {
  config: DiscordAppConfig;
  has_bot_token: boolean;
  interactions_path: string;
  routes: string[];
  slash_commands: Array<{
    name: string;
    description: string;
    options?: Array<{ name: string; description: string }>;
  }>;
}

export interface TemplateField {
  name: string;
  value: string;
  inline: boolean;
}

export interface DestinationFormatSpec {
  display_name: string;
  markup: "commonmark" | "discord_markdown" | "html" | "plain" | "json" | "slack_mrkdwn";
  preview_style: "embed" | "email" | "sms" | "push" | "json" | "plain";
  max_title_chars: number | null;
  max_body_chars: number | null;
  max_total_chars: number | null;
  recommended_body_chars: number | null;
  segment_chars: number | null;
  max_fields: number;
  max_field_name_chars: number | null;
  max_field_value_chars: number | null;
  max_footer_chars: number | null;
  supports_color: boolean;
  supports_inline_fields: boolean;
  supports_links: boolean;
  supports_media: boolean;
  max_media_items: number;
  supports_update: boolean;
  supports_tags: boolean;
  supports_actions?: boolean;
  max_actions?: number;
  max_action_label_chars?: number | null;
  notes: string;
  source: "manifest" | "queried" | "default";
}

export interface ReportTemplate {
  template_id: string;
  name: string;
  description: string;
  target_type: string;
  target_destination?: string;
  campaign_id?: string | null;
  title: string;
  body: string;
  fields: TemplateField[];
  media?: MessageMedia[];
  tags?: string[];
  actions?: MessageAction[];
  footer: string;
  url: string;
  severity: "info" | "success" | "warning" | "error";
  color: number | null;
  post_mode: "create" | "update_or_create";
  update_key: string;
  batch_mode: "per_event" | "latest" | "summary_list";
  item_template: string;
}

export interface DestinationGroup {
  name: string;
  description: string;
  category: string;
  destinations: string[];
}

export interface Campaign {
  campaign_id: string;
  name: string;
  description: string;
  domain: string;
  color: string;
  enabled: boolean;
  tags: string[];
  targets: string[];
  enrichers: string[];
  destinations: string[];
  destination_groups: string[];
  templates: string[];
  routes: string[];
  variables: Record<string, any>;
}
