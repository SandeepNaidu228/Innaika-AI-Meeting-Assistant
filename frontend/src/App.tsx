
import { lazy, Suspense, useState } from "react";
import {
  NavLink,
  Route,
  Routes,
  Link,
  useNavigate,
  useLocation,
  Navigate,
} from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import {
  LayoutDashboard,
  Upload,
  Search,
  MessageSquareText,
  Users,
  Settings,
  Sun,
  Moon,
  Bell,
  Plus,
  LogOut,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Sparkles,
  ChevronDown,
} from "lucide-react";

import { useTheme } from "./theme";
import { AuthProvider, useAuth } from "./contexts/AuthContext";
import { usePendingAction } from "./hooks/usePending";
import { Login } from "./pages/Login";
import { Dashboard } from "./pages/Dashboard";
import { BrandMark } from "./components/BrandMark";

const NewMeeting = lazy(() =>
  import("./pages/NewMeeting").then((m) => ({ default: m.NewMeeting })),
);
const MeetingDetail = lazy(() =>
  import("./pages/MeetingDetail").then((m) => ({ default: m.MeetingDetail })),
);
const EditSpeakers = lazy(() =>
  import("./pages/EditSpeakers").then((m) => ({ default: m.EditSpeakers })),
);
const SearchPage = lazy(() =>
  import("./pages/Search").then((m) => ({ default: m.Search })),
);
const Chat = lazy(() =>
  import("./pages/Chat").then((m) => ({ default: m.Chat })),
);
const SettingsPage = lazy(() =>
  import("./pages/Settings").then((m) => ({ default: m.Settings })),
);
const UsersPage = lazy(() =>
  import("./pages/Users").then((m) => ({ default: m.Users })),
);

function RouteFallback() {
  return (
    <div className="auth-loading">
      <div className="auth-spinner" />
    </div>
  );
}

function SidebarLink({
  to,
  label,
  icon,
  collapsed,
  end,
  onNavigate,
}: {
  to: string;
  label: string;
  icon: React.ReactNode;
  collapsed: boolean;
  end?: boolean;
  onNavigate?: () => void;
}) {
  return (
    <NavLink
      to={to}
      end={end}
      onClick={onNavigate}
      title={collapsed ? label : undefined}
      className={({ isActive }) =>
        `innaika-nav-link${isActive ? " active" : ""}`
      }
    >
      <span className="innaika-nav-link__icon">{icon}</span>
      {!collapsed && <span>{label}</span>}
    </NavLink>
  );
}

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { authenticated, username, loading } = useAuth();

  if (loading) return <RouteFallback />;
  if (!authenticated || !username) return <Navigate to="/login" replace />;

  return <>{children}</>;
}

function PublicRoute({ children }: { children: React.ReactNode }) {
  const { authenticated, username, loading } = useAuth();

  if (loading) return <RouteFallback />;
  if (authenticated && username) return <Navigate to="/" replace />;

  return <>{children}</>;
}

export function App() {
  return (
    <AuthProvider>
      <AppContent />
    </AuthProvider>
  );
}

function AppContent() {
  const [collapsed, setCollapsed] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [query, setQuery] = useState("");

  const [, resolvedTheme, setTheme] = useTheme();
  const navigate = useNavigate();
  const location = useLocation();
  const { logout, username } = useAuth();
  const logoutAction = usePendingAction();

  const isAuthPage = location.pathname === "/login";

  const pageTitle = (() => {
    const path = location.pathname;

    if (path === "/") return "Overview";
    if (path === "/meetings/new") return "New meeting";
    if (path === "/search") return "Search";
    if (path === "/chat") return "Ask Innaika";
    if (path === "/settings") return "Settings";
    if (path === "/users") return "Team management";
    if (path.includes("/edit-speakers")) return "Edit speakers";
    if (path.startsWith("/meetings/")) return "Meeting workspace";

    return "Workspace";
  })();

  function handleGlobalSearch(e: React.FormEvent) {
    e.preventDefault();

    const trimmed = query.trim();
    if (!trimmed) return;

    navigate(`/search?q=${encodeURIComponent(trimmed)}`);
    setQuery("");
    setSidebarOpen(false);
  }

  function closeMobileSidebar() {
    setSidebarOpen(false);
  }

  if (isAuthPage) {
    return (
      <div className="auth-shell">
        <Suspense fallback={<RouteFallback />}>
          <Routes location={location}>
            <Route
              path="/login"
              element={
                <PublicRoute>
                  <Login />
                </PublicRoute>
              }
            />
          </Routes>
        </Suspense>
      </div>
    );
  }

  return (
    <div className="innaika-app">
      {sidebarOpen && (
        <button
          className="innaika-sidebar-overlay"
          onClick={closeMobileSidebar}
          aria-label="Close navigation"
        />
      )}

      <motion.aside
        className={[
          "innaika-sidebar",
          collapsed ? "is-collapsed" : "",
          sidebarOpen ? "is-open" : "",
        ].join(" ")}
        initial={{ x: -18, opacity: 0 }}
        animate={{ x: 0, opacity: 1 }}
        transition={{ duration: 0.25 }}
      >
        <div className="innaika-sidebar__top">
          <Link to="/" className="innaika-sidebar__brand" onClick={closeMobileSidebar}>
            <BrandMark compact={collapsed} />
          </Link>

          {!collapsed && (
            <span className="innaika-sidebar__workspace-tag">
              WORKSPACE
            </span>
          )}
        </div>

        <div className="innaika-sidebar__content">
          <div className="innaika-nav-section">
            {!collapsed && (
              <span className="innaika-nav-section__label">Workspace</span>
            )}

            <SidebarLink
              to="/"
              end
              label="Overview"
              icon={<LayoutDashboard size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />

            <SidebarLink
              to="/meetings/new"
              label="New meeting"
              icon={<Plus size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />

            <SidebarLink
              to="/search"
              label="Search meetings"
              icon={<Search size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />
          </div>

          <div className="innaika-nav-section">
            {!collapsed && (
              <span className="innaika-nav-section__label">Intelligence</span>
            )}

            <SidebarLink
              to="/chat"
              label="Ask Innaika"
              icon={<MessageSquareText size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />
          </div>

          <div className="innaika-nav-section">
            {!collapsed && (
              <span className="innaika-nav-section__label">Manage</span>
            )}

            <SidebarLink
              to="/settings"
              label="Integrations & settings"
              icon={<Settings size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />

            <SidebarLink
              to="/users"
              label="Team members"
              icon={<Users size={18} />}
              collapsed={collapsed}
              onNavigate={closeMobileSidebar}
            />
          </div>
        </div>

        <div className="innaika-sidebar__bottom">
          {!collapsed && (
            <div className="innaika-sidebar__upgrade">
              <div className="innaika-sidebar__upgrade-icon">
                <Sparkles size={17} />
              </div>
              <div>
                <strong>Meeting intelligence</strong>
                <span>Your conversations, organized.</span>
              </div>
            </div>
          )}

          <button
            className="innaika-collapse-button"
            onClick={() => setCollapsed((v) => !v)}
            title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          >
            {collapsed ? (
              <PanelLeftOpen size={18} />
            ) : (
              <PanelLeftClose size={18} />
            )}
            {!collapsed && <span>Collapse sidebar</span>}
          </button>
        </div>
      </motion.aside>

      <div className={`innaika-main${collapsed ? " sidebar-collapsed" : ""}`}>
        <header className="innaika-topbar">
          <div className="innaika-topbar__left">
            <button
              className="innaika-mobile-menu"
              onClick={() => setSidebarOpen(true)}
              aria-label="Open navigation"
            >
              <Menu size={20} />
            </button>

            <div className="innaika-breadcrumb">
              <span>Workspace</span>
              <span className="innaika-breadcrumb__separator">/</span>
              <strong>{pageTitle}</strong>
            </div>
          </div>

          <div className="innaika-topbar__right">
            <form
              className="innaika-global-search"
              onSubmit={handleGlobalSearch}
              role="search"
            >
              <Search size={16} />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search anything..."
                aria-label="Search meetings"
              />
              <kbd>⌘ K</kbd>
            </form>

            <Link
              to="/meetings/new"
              className="innaika-topbar__create"
            >
              <Plus size={17} />
              <span>New meeting</span>
            </Link>

            <button
              className="innaika-icon-button"
              onClick={() =>
                setTheme(resolvedTheme === "dark" ? "light" : "dark")
              }
              aria-label="Toggle theme"
              title="Toggle theme"
            >
              {resolvedTheme === "dark" ? (
                <Sun size={18} />
              ) : (
                <Moon size={18} />
              )}
            </button>

            <button
              className="innaika-icon-button innaika-notification-button"
              aria-label="Notifications"
              title="Notifications"
            >
              <Bell size={18} />
              <span />
            </button>

            <div className="innaika-profile">
              <div className="innaika-profile__avatar">
                {(username || "U").slice(0, 1).toUpperCase()}
              </div>

              <div className="innaika-profile__details">
                <strong>{username || "User"}</strong>
                <span>Workspace member</span>
              </div>

              <button
                className="innaika-profile__logout"
                onClick={() => logoutAction.run(() => logout())}
                disabled={logoutAction.pending}
                title="Logout"
                aria-label="Logout"
              >
                <LogOut size={17} />
              </button>
            </div>
          </div>
        </header>

        <main className="innaika-content">
          <AnimatePresence mode="wait">
            <motion.div
              key={location.pathname}
              className="innaika-page"
              initial={{ opacity: 0, y: 8 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -5 }}
              transition={{ duration: 0.2 }}
            >
              <Suspense fallback={<RouteFallback />}>
                <Routes location={location}>
                  <Route
                    path="/"
                    element={
                      <ProtectedRoute>
                        <Dashboard />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/meetings/new"
                    element={
                      <ProtectedRoute>
                        <NewMeeting />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/meetings/:id"
                    element={
                      <ProtectedRoute>
                        <MeetingDetail />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/meetings/:id/edit-speakers"
                    element={
                      <ProtectedRoute>
                        <EditSpeakers />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/search"
                    element={
                      <ProtectedRoute>
                        <SearchPage />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/chat"
                    element={
                      <ProtectedRoute>
                        <Chat />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/users"
                    element={
                      <ProtectedRoute>
                        <UsersPage />
                      </ProtectedRoute>
                    }
                  />

                  <Route
                    path="/settings"
                    element={
                      <ProtectedRoute>
                        <SettingsPage />
                      </ProtectedRoute>
                    }
                  />

                  <Route path="*" element={<Navigate to="/" replace />} />
                </Routes>
              </Suspense>
            </motion.div>
          </AnimatePresence>

          <footer className="innaika-footer">
            <span>© {new Date().getFullYear()} Innaika</span>
            <span>Intelligence for every conversation.</span>
          </footer>
        </main>
      </div>
    </div>
  );
}
