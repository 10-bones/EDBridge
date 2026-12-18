import React, { useEffect, useState } from "react";
import { LayoutDashboard, FileEdit, GitBranch, Settings, LogOut, Radio, Database, ShoppingCart } from "lucide-react";
import { api, AuthStatus } from "./api";
import { SetupWizard } from "./views/SetupWizard";
import { LoginView } from "./views/LoginView";
import { DashboardView } from "./views/DashboardView";
import { ReportBuilderView } from "./views/ReportBuilderView";
import { RoutesView } from "./views/RoutesView";
import { ConfigView } from "./views/ConfigView";
import { EventsView } from "./views/EventsView";
import { BuildsView } from "./views/BuildsView";

type Page = "dashboard" | "builds" | "events" | "reports" | "routes" | "config";

export const App: React.FC = () => {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [page, setPage] = useState<Page>("dashboard");
  const [toast, setToast] = useState<{ msg: string; err?: boolean } | null>(null);

  const notify = (msg: string, isErr = false) => {
    setToast({ msg, err: isErr });
    setTimeout(() => setToast(null), 3500);
  };

  const checkAuth = async () => {
    try {
      const st = await api<AuthStatus>("/api/v1/auth/status");
      setAuth(st);
    } catch (err: any) {
      notify(err.message, true);
    }
  };

  useEffect(() => {
    checkAuth();
  }, []);

  const logout = async () => {
    await api("/api/v1/auth/logout", { method: "POST" });
    checkAuth();
  };

  if (!auth) {
    return <div className="center-wrap muted">Connecting to ED-Bridge...</div>;
  }
  if (auth.needs_setup) {
    return <SetupWizard onComplete={checkAuth} />;
  }
  if (!auth.authenticated) {
    return <LoginView onLogin={checkAuth} />;
  }

  return (
    <div className="layout">
      <aside className="sidebar">
        <div className="brand">
          <Radio size={22} color="var(--accent)" />
          <div>
            <div className="brand-title">ED-BRIDGE</div>
            <div className="brand-sub">Studio • {auth.auth_mode}</div>
          </div>
        </div>

        <nav className="nav">
          <button className={`nav-btn ${page === "dashboard" ? "active" : ""}`} onClick={() => setPage("dashboard")}>
            <LayoutDashboard size={16} /> Dashboard
          </button>
          <button className={`nav-btn ${page === "builds" ? "active" : ""}`} onClick={() => setPage("builds")}>
            <ShoppingCart size={16} /> Builds & Markets
          </button>
          <button className={`nav-btn ${page === "events" ? "active" : ""}`} onClick={() => setPage("events")}>
            <Database size={16} /> Event Inspector
          </button>
          <button className={`nav-btn ${page === "reports" ? "active" : ""}`} onClick={() => setPage("reports")}>
            <FileEdit size={16} /> Report Builder
          </button>
          <button className={`nav-btn ${page === "routes" ? "active" : ""}`} onClick={() => setPage("routes")}>
            <GitBranch size={16} /> Routes & Schedules
          </button>
          {auth.user?.role === "admin" && (
            <button className={`nav-btn ${page === "config" ? "active" : ""}`} onClick={() => setPage("config")}>
              <Settings size={16} /> Configuration
            </button>
          )}
        </nav>

        <div className="sidebar-footer">
          <div>Signed in: <b>{auth.user?.username}</b> ({auth.user?.role})</div>
          {auth.auth_mode === "remote" && (
            <button className="sm" onClick={logout}><LogOut size={12} /> Sign Out</button>
          )}
        </div>
      </aside>

      <main className="content">
        {page === "dashboard" && <DashboardView notify={notify} />}
        {page === "builds" && <BuildsView notify={notify} />}
        {page === "events" && <EventsView notify={notify} />}
        {page === "reports" && <ReportBuilderView notify={notify} />}
        {page === "routes" && <RoutesView notify={notify} />}
        {page === "config" && <ConfigView notify={notify} />}
      </main>

      {toast && <div className={`toast ${toast.err ? "err" : ""}`}>{toast.msg}</div>}
    </div>
  );
};
