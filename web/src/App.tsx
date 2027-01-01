import React, { Suspense, lazy, useEffect, useRef, useState } from "react";
import {
  Bot,
  Box,
  Database,
  FileEdit,
  FolderKanban,
  GitBranch,
  Inbox,
  LayoutDashboard,
  LogOut,
  Package,
  Radio,
  Settings,
  ShoppingCart,
} from "lucide-react";
import {
  api,
  AuthStatus,
  BridgePackSummary,
  Campaign,
  StudioTabSpec,
  UpdateStatusResponse,
} from "./api";
import { SetupWizard } from "./views/SetupWizard";
import { LoginView } from "./views/LoginView";
import { DashboardView } from "./views/DashboardView";
import type { ConfigTab } from "./views/ConfigView";
import { VocabularyProvider, DEFAULT_BRANDING, DEFAULT_VOCABULARY } from "./vocabulary";

const ReportBuilderView = lazy(() =>
  import("./views/ReportBuilderView").then((m) => ({ default: m.ReportBuilderView })),
);
const RoutesView = lazy(() =>
  import("./views/RoutesView").then((m) => ({ default: m.RoutesView })),
);
const DeliveriesView = lazy(() =>
  import("./views/DeliveriesView").then((m) => ({ default: m.DeliveriesView })),
);
const ConfigView = lazy(() =>
  import("./views/ConfigView").then((m) => ({ default: m.ConfigView })),
);
const EventsView = lazy(() =>
  import("./views/EventsView").then((m) => ({ default: m.EventsView })),
);
const CampaignsView = lazy(() =>
  import("./views/CampaignsView").then((m) => ({ default: m.CampaignsView })),
);
const AssistantView = lazy(() =>
  import("./views/AssistantView").then((m) => ({ default: m.AssistantView })),
);
const SandboxedPluginTab = lazy(() =>
  import("./components/SandboxedPluginTab").then((m) => ({ default: m.SandboxedPluginTab })),
);
const PacksPanel = lazy(() =>
  import("./components/PacksPanel").then((m) => ({ default: m.PacksPanel })),
);
const PackOnboardingView = lazy(() =>
  import("./components/PackOnboardingView").then((m) => ({ default: m.PackOnboardingView })),
);

interface ViewErrorBoundaryProps {
  resetKey: string;
  children: React.ReactNode;
}

interface ViewErrorBoundaryState {
  error: Error | null;
}

class ViewErrorBoundary extends React.Component<ViewErrorBoundaryProps, ViewErrorBoundaryState> {
  state: ViewErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ViewErrorBoundaryState {
    return { error };
  }

  componentDidUpdate(prevProps: ViewErrorBoundaryProps) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null });
    }
  }

  render() {
    if (this.state.error) {
      return (
        <div className="card">
          <h2 style={{ marginTop: 0 }}>View failed to load</h2>
          <p className="muted" style={{ fontSize: "0.84rem" }}>
            {this.state.error.message || "A lazy view chunk failed to load (Studio may have been upgraded)."}
          </p>
          <div className="row" style={{ gap: 8 }}>
            <button className="primary sm" onClick={() => window.location.reload()}>
              Reload Studio
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

type CorePage =
  | "dashboard"
  | "campaigns"
  | "packs"
  | "assistant"
  | "events"
  | "reports"
  | "routes"
  | "deliveries"
  | "config";
type Page = CorePage | `plugin:${string}`;

function renderTabIcon(icon: string) {
  if (icon === "shopping-cart") return <ShoppingCart size={16} />;
  if (icon === "database") return <Database size={16} />;
  if (icon === "radio") return <Radio size={16} />;
  return <Box size={16} />;
}

export const App: React.FC = () => {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [page, setPage] = useState<Page>("dashboard");
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [pluginTabs, setPluginTabs] = useState<StudioTabSpec[]>([]);
  const [packs, setPacks] = useState<BridgePackSummary[]>([]);
  const [updateStatus, setUpdateStatus] = useState<UpdateStatusResponse | null>(null);
  const [aiActive, setAiActive] = useState<boolean>(false);
  const [configInitialTab, setConfigInitialTab] = useState<ConfigTab>("extensions");
  const [packsInitialTab, setPacksInitialTab] = useState<"upload" | "url" | "catalog">("upload");
  const [branding, setBranding] = useState<Record<string, string>>(DEFAULT_BRANDING as any);
  const [vocabulary, setVocabulary] = useState<Record<string, string>>(DEFAULT_VOCABULARY);
  const [activeCampaignId, setActiveCampaignId] = useState<string>("");
  const [deliveriesInitialTab, setDeliveriesInitialTab] = useState<"outbox" | "history">("outbox");
  const [outboxAttentionCount, setOutboxAttentionCount] = useState<number>(0);
  const [simEvent, setSimEvent] = useState<{ event: any; label: string; userId: string } | null>(
    null,
  );
  const [toast, setToast] = useState<{ msg: string; err?: boolean } | null>(null);
  const authGenRef = useRef<number>(0);
  const lastUserIdRef = useRef<string | null>(null);

  const notify = (msg: string, isErr = false) => {
    setToast({ msg, err: isErr });
    setTimeout(() => setToast(null), 3500);
  };

  const clearIdentityWorkspaceState = () => {
    setCampaigns([]);
    setPluginTabs([]);
    setPacks([]);
    setAiActive(false);
    setUpdateStatus(null);
    setActiveCampaignId("");
    setOutboxAttentionCount(0);
    setSimEvent(null);
  };

  const refreshUpdateStatus = async (isAdmin: boolean, gen = authGenRef.current) => {
    if (!isAdmin) {
      if (authGenRef.current === gen) setUpdateStatus(null);
      return;
    }
    try {
      const st = await api<UpdateStatusResponse>("/api/v1/updates/status");
      if (authGenRef.current !== gen) return;
      setUpdateStatus(st);
    } catch {
      // Non-fatal: leave last known badge state intact
    }
  };

  const loadWorkspaceMeta = async (isAdmin = false, gen = authGenRef.current) => {
    try {
      const [campRes, schemaRes] = await Promise.all([
        api("/api/v1/campaigns").catch(() => ({ campaigns: [] })),
        api("/api/v1/schemas").catch(() => ({ studio_ui: { tabs: [] } })),
      ]);
      if (authGenRef.current !== gen) return;
      setCampaigns(campRes.campaigns || []);
      const tabs: StudioTabSpec[] = schemaRes.studio_ui?.tabs || [];
      setPluginTabs(tabs);
      setPacks(schemaRes.studio_ui?.packs || []);
      setAiActive(Boolean(schemaRes.studio_ui?.ai?.active));
      if (schemaRes.studio_ui?.branding) setBranding(schemaRes.studio_ui.branding);
      if (schemaRes.studio_ui?.vocabulary) setVocabulary(schemaRes.studio_ui.vocabulary);
      setPage((cur) => {
        if (cur.startsWith("plugin:")) {
          const tid = cur.slice("plugin:".length);
          if (!tabs.some((t) => t.tab_id === tid)) return "dashboard";
        }
        return cur;
      });
      await refreshUpdateStatus(isAdmin, gen);
    } catch {
      if (authGenRef.current !== gen) return;
      setCampaigns([]);
      setPluginTabs([]);
    }
  };

  const checkAuth = async () => {
    const gen = ++authGenRef.current;
    try {
      const st = await api<AuthStatus>("/api/v1/auth/status");
      if (authGenRef.current !== gen) return;
      const nextUid = st.authenticated ? st.user?.user_id || "" : null;
      if (lastUserIdRef.current !== nextUid) {
        lastUserIdRef.current = nextUid;
        clearIdentityWorkspaceState();
      }
      setAuth(st);
      if (st.branding) setBranding(st.branding);
      if (st.vocabulary) setVocabulary(st.vocabulary);
      if (st.authenticated) {
        setSimEvent((cur) =>
          cur && cur.userId && cur.userId !== (st.user?.user_id || "") ? null : cur,
        );
        void loadWorkspaceMeta(st.user?.role === "admin", gen);
      } else {
        clearIdentityWorkspaceState();
      }
    } catch (err: any) {
      if (authGenRef.current === gen) notify(err.message, true);
    }
  };

  useEffect(() => {
    checkAuth();
  }, []);

  useEffect(() => {
    if (!auth?.authenticated || auth.user?.role !== "admin" || !updateStatus?.enabled) {
      return;
    }
    const id = window.setInterval(() => {
      void refreshUpdateStatus(true, authGenRef.current);
    }, 10 * 60 * 1000);
    return () => window.clearInterval(id);
  }, [auth?.authenticated, auth?.user?.user_id, auth?.user?.role, updateStatus?.enabled]);

  const logout = async () => {
    authGenRef.current += 1;
    lastUserIdRef.current = null;
    clearIdentityWorkspaceState();
    await api("/api/v1/auth/logout", { method: "POST" });
    void checkAuth();
  };

  if (!auth) {
    return <div className="center-wrap muted">Connecting to ED-Bridge...</div>;
  }
  if (auth.needs_setup) {
    return (
      <SetupWizard
        initialAuthMode={auth.auth_mode}
        setupFields={auth.setup_fields || []}
        postSetupHints={auth.post_setup_hints || []}
        onComplete={checkAuth}
      />
    );
  }
  if (!auth.authenticated) {
    return <LoginView onLogin={checkAuth} />;
  }
  if (auth.user?.role === "admin" && auth.packs_onboarding_needed) {
    return (
      <VocabularyProvider branding={branding} vocabulary={vocabulary}>
        <ViewErrorBoundary resetKey="onboarding">
          <Suspense fallback={<div className="center-wrap muted">Loading Pack Store...</div>}>
            <PackOnboardingView
              notify={notify}
              onComplete={async (targetPage) => {
                await checkAuth();
                await loadWorkspaceMeta(true);
                if (targetPage === "packs") {
                  setPacksInitialTab("upload");
                  setPage("packs");
                } else {
                  setPage("dashboard");
                }
              }}
            />
          </Suspense>
        </ViewErrorBoundary>
        {toast && <div className={`toast ${toast.err ? "err" : ""}`}>{toast.msg}</div>}
      </VocabularyProvider>
    );
  }

  const activePluginTab = page.startsWith("plugin:")
    ? pluginTabs.find((t) => `plugin:${t.tab_id}` === page) || null
    : null;
  const brandTitle = branding.app_title || DEFAULT_BRANDING.app_title;
  const groupSingular = vocabulary.group || DEFAULT_VOCABULARY.group;
  const groupPlural = vocabulary.groups || DEFAULT_VOCABULARY.groups;
  const hasCompanions = packs.some((p) => (p.companions || []).length > 0);

  return (
    <VocabularyProvider branding={branding} vocabulary={vocabulary}>
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">
          <Radio size={22} color="var(--accent)" />
          <div>
            <div className="brand-title">{brandTitle.toUpperCase()}</div>
            <div className="brand-sub">Studio • {auth.auth_mode}</div>
          </div>
        </div>

        {campaigns.length > 0 && (
          <div style={{ marginBottom: "0.75rem", padding: "0 0.2rem" }}>
            <div className="muted" style={{ fontSize: "0.68rem", textTransform: "uppercase", letterSpacing: "0.05em", marginBottom: 3 }}>
              Active {groupSingular}
            </div>
            <select
              style={{ fontSize: "0.78rem", padding: "0.3rem 0.45rem" }}
              value={activeCampaignId}
              onChange={(e) => setActiveCampaignId(e.target.value)}
            >
              <option value="">All {groupPlural} ({campaigns.length})</option>
              {campaigns.map((c) => (
                <option key={c.campaign_id} value={c.campaign_id}>
                  {c.name || c.campaign_id}
                </option>
              ))}
            </select>
          </div>
        )}

        <nav className="nav">
          <button className={`nav-btn ${page === "dashboard" ? "active" : ""}`} onClick={() => setPage("dashboard")}>
            <LayoutDashboard size={16} /> Dashboard
          </button>
          <button className={`nav-btn ${page === "campaigns" ? "active" : ""}`} onClick={() => setPage("campaigns")}>
            <FolderKanban size={16} /> {groupPlural}
          </button>
          {pluginTabs.map((t) => (
            <button
              key={t.tab_id}
              className={`nav-btn ${page === `plugin:${t.tab_id}` ? "active" : ""}`}
              onClick={() => setPage(`plugin:${t.tab_id}`)}
              title={t.description || t.label}
            >
              {renderTabIcon(t.icon)} {t.label}
            </button>
          ))}
          <button className={`nav-btn ${page === "events" ? "active" : ""}`} onClick={() => setPage("events")}>
            <Database size={16} /> Event Inspector
          </button>
          <button className={`nav-btn ${page === "reports" ? "active" : ""}`} onClick={() => setPage("reports")}>
            <FileEdit size={16} /> Report Builder
          </button>
          <button className={`nav-btn ${page === "routes" ? "active" : ""}`} onClick={() => setPage("routes")}>
            <GitBranch size={16} /> Routes & Schedules
          </button>
          <button
            className={`nav-btn ${page === "deliveries" ? "active" : ""}`}
            onClick={() => {
              setDeliveriesInitialTab("outbox");
              setPage("deliveries");
            }}
          >
            <Inbox size={16} /> Deliveries &amp; History
            {outboxAttentionCount > 0 && (
              <span
                id="sidebar-outbox-badge"
                className="badge b-error"
                style={{ marginLeft: "auto", fontSize: "0.62rem", padding: "0.08rem 0.38rem" }}
                title={`${outboxAttentionCount} delivery item(s) need attention`}
              >
                {outboxAttentionCount}
              </span>
            )}
          </button>
          {(hasCompanions || packs.length > 0 || auth.user?.role === "admin") && (
            <button className={`nav-btn ${page === "packs" ? "active" : ""}`} onClick={() => setPage("packs")}>
              <Package size={16} /> Packs &amp; Clients
              {updateStatus && updateStatus.total_updates_available > 0 && (
                <span
                  id="sidebar-updates-badge"
                  className="badge b-warn"
                  style={{ marginLeft: "auto", fontSize: "0.62rem", padding: "0.08rem 0.38rem" }}
                  title={[
                    updateStatus.core_update_available && updateStatus.core?.latest_version
                      ? `Core v${updateStatus.core.latest_version}`
                      : "",
                    updateStatus.pack_updates_available > 0
                      ? `${updateStatus.pack_updates_available} pack update(s)`
                      : "",
                  ]
                    .filter(Boolean)
                    .join(" + ")}
                >
                  {updateStatus.total_updates_available}
                </span>
              )}
            </button>
          )}
          <button className={`nav-btn ${page === "assistant" ? "active" : ""}`} onClick={() => setPage("assistant")}>
            <Bot size={16} /> AI Assistant
            {aiActive && (
              <span className="badge b-ok" style={{ marginLeft: "auto", fontSize: "0.62rem", padding: "0.08rem 0.35rem" }}>
                ON
              </span>
            )}
          </button>
          {auth.user?.role === "admin" && (
            <button
              className={`nav-btn ${page === "config" ? "active" : ""}`}
              onClick={() => {
                setConfigInitialTab("extensions");
                setPage("config");
              }}
            >
              <Settings size={16} /> Configuration
              {updateStatus?.core_update_available && updateStatus.core?.latest_version && (
                <span
                  id="sidebar-core-update-badge"
                  className="badge b-warn"
                  style={{ marginLeft: "auto", fontSize: "0.62rem", padding: "0.08rem 0.35rem" }}
                  title={`Core v${updateStatus.core.latest_version} available`}
                >
                  v{updateStatus.core.latest_version}
                </span>
              )}
            </button>
          )}
        </nav>

        <div className="sidebar-footer">
          <div>
            Signed in: <b>{auth.user?.username}</b> ({auth.user?.role})
            {auth.auth_source === "proxy" && (
              <span className="tag" style={{ marginLeft: 4 }}>SSO</span>
            )}
          </div>
          {auth.auth_mode === "remote" && auth.auth_source !== "proxy" && (
            <button className="sm" onClick={logout}><LogOut size={12} /> Sign Out</button>
          )}
        </div>
      </aside>

      <main className="content">
        <ViewErrorBoundary resetKey={page}>
          <Suspense fallback={<div className="card muted">Loading view...</div>}>
          {page === "dashboard" && (
            <DashboardView
              key={auth.user?.user_id || "anon"}
              notify={notify}
              user={auth.user}
              packsCount={packs.length}
              onOpenPackStore={() => {
                setPacksInitialTab("catalog");
                setPage("packs");
              }}
              onOpenDeliveries={(targetTab) => {
                setDeliveriesInitialTab(targetTab);
                setPage("deliveries");
              }}
              onCountsChange={(counts) =>
                setOutboxAttentionCount(counts.pending + counts.dead_letter + counts.uncertain)
              }
            />
          )}
          {page === "campaigns" && (
            <CampaignsView
              notify={notify}
              user={auth.user}
              onSelectCampaign={(cid) => {
                setActiveCampaignId(cid);
                setPage("reports");
              }}
              onChanged={() => loadWorkspaceMeta(auth.user?.role === "admin")}
            />
          )}
          {activePluginTab && (
            <SandboxedPluginTab key={activePluginTab.tab_id} tab={activePluginTab} notify={notify} />
          )}
          {page === "packs" && (
            <PacksPanel
              notify={notify}
              user={auth.user}
              initialTab={packsInitialTab}
              onOpenUpdateSettings={() => {
                setConfigInitialTab("security");
                setPage("config");
              }}
              onUpdatesChanged={() => refreshUpdateStatus(auth.user?.role === "admin")}
              onPacksChanged={async () => {
                await checkAuth();
                await loadWorkspaceMeta(auth.user?.role === "admin");
              }}
            />
          )}
          {page === "assistant" && (
            <AssistantView
              notify={notify}
              user={auth.user}
              onOpenAiConfig={() => {
                setConfigInitialTab("ai");
                setPage("config");
              }}
            />
          )}
          {page === "events" && (
            <EventsView
              key={auth.user?.user_id || "anon"}
              notify={notify}
              onSimulateEvent={(ev, label) => {
                setSimEvent({
                  event: ev,
                  label,
                  userId: auth.user?.user_id || "",
                });
                setPage("routes");
              }}
            />
          )}
          {page === "reports" && (
            <ReportBuilderView
              key={auth.user?.user_id || "anon"}
              notify={notify}
              user={auth.user}
              activeCampaignId={activeCampaignId}
            />
          )}
          {page === "routes" && (
            <RoutesView
              key={auth.user?.user_id || "anon"}
              notify={notify}
              user={auth.user}
              activeCampaignId={activeCampaignId}
              initialSimEvent={
                simEvent && (!simEvent.userId || simEvent.userId === (auth.user?.user_id || ""))
                  ? { event: simEvent.event, label: simEvent.label }
                  : null
              }
              onConsumeSimEvent={() => setSimEvent(null)}
            />
          )}
          {page === "deliveries" && (
            <DeliveriesView
              key={auth.user?.user_id || "anon"}
              notify={notify}
              user={auth.user}
              activeCampaignId={activeCampaignId}
              initialTab={deliveriesInitialTab}
              onCountsChange={(counts) =>
                setOutboxAttentionCount(counts.pending + counts.dead_letter + counts.uncertain)
              }
            />
          )}
          {page === "config" && auth.user?.role === "admin" && (
            <ConfigView
              notify={notify}
              user={auth.user}
              authMode={auth.auth_mode}
              initialTab={configInitialTab}
              onAuthChange={async () => {
                await checkAuth();
                await loadWorkspaceMeta(auth.user?.role === "admin");
              }}
            />
          )}
          </Suspense>
        </ViewErrorBoundary>
      </main>

      {toast && <div className={`toast ${toast.err ? "err" : ""}`}>{toast.msg}</div>}
    </div>
    </VocabularyProvider>
  );
};
