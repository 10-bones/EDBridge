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
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data as T;
}

export interface AuthStatus {
  auth_mode: "local" | "remote";
  needs_setup: boolean;
  has_admin: boolean;
  authenticated: boolean;
  user: { user_id: string; username: string; role: "admin" | "operator" | "commander"; cmdr_name?: string } | null;
}

export interface TemplateField {
  name: string;
  value: string;
  inline: boolean;
}

export interface ReportTemplate {
  template_id: string;
  name: string;
  description: string;
  target_type: string;
  title: string;
  body: string;
  fields: TemplateField[];
  footer: string;
  url: string;
  severity: "info" | "success" | "warning" | "error";
  color: number | null;
  post_mode: "create" | "update_or_create";
  update_key: string;
  batch_mode: "per_event" | "latest" | "summary_list";
  item_template: string;
}
