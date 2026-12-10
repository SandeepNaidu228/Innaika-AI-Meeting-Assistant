import { lazy, Suspense, useState } from "react";
import { NavLink, Route, Routes, Link, useNavigate, useLocation, Navigate } from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import {
  LayoutDashboard,
  Upload,
  Search,
  MessagesSquare,
  Users,
  Settings,
  Sun,
  Moon,
  Bell,
  Plus,
  Video,
  LogOut,
  Menu,
} from "lucide-react";
import { useTheme } from "./theme";
import { AuthProvider, useAuth } from "./contexts/AuthContext";
import { usePendingAction } from "./hooks/usePending";
import { Login } from "./pages/Login";
import { Dashboard } from "./pages/Dashboard";

// Route-level code splitting: the initial bundle keeps only the shell,
// login and dashboard. Heavier pages (meeting detail + audio/markdown,
// AI chat, settings, users, search, upload) are downloaded on first
// navigation, which materially shrinks the initial JS payload.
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
const Chat = lazy(() => import("./pages/Chat").then((m) => ({ default: m.Chat })));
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

function SidebarLink({ to, label, icon, collapsed, end }: {
  to: string;
  label: string;
  icon: React.ReactNode;
  collapsed: boolean;
  end?: boolean;
}): React.ReactNode {
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) => `sidebar__link${isActive ? " active" : ""}`}
      title={collapsed ? label : undefined}
    >
      {icon}
      {!collapsed && <span className="sidebar__link-text">{label}</span>}
    </NavLink>
  );
}

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { authenticated, username, loading } = useAuth();

  if (loading) {
    return (
      <div className="auth-loading">
        <div className="auth-spinner" />
      </div>
    );
  }

  if (!authenticated || !username) {
    return <Navigate to="/login" replace />;
  }
  return children;
}

function PublicRoute({ children }: { children: React.ReactNode }) {
  const { authenticated, username, loading } = useAuth();

  if (loading) {
    return (
      <div className="auth-loading">
        <div className="auth-spinner" />
      </div>
    );
  }

  if (authenticated && username) {
    return <Navigate to="/" replace />;
  }
  return children;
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
  const { logout } = useAuth();
  // Pending state for the navbar logout action: shows feedback and blocks
  // duplicate POST /auth/logout calls while the request is in flight.
  const logoutAction = usePendingAction();

  const isAuthPage = location.pathname === "/login";

  // Auth pages render a dedicated, standalone layout: no sidebar, navbar,
  // search, meeting actions, or footer — authentication content only.
  if (isAuthPage) {
    return (
      <div className="auth-shell">
        <Suspense fallback={<RouteFallback />}>
          <Routes location={location}>
            <Route path="/login" element={<PublicRoute><Login /></PublicRoute>} />
          </Routes>
        </Suspense>
      </div>
    );
  }

  function handleGlobalSearch(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = query.trim();
    if (!trimmed) return;
    navigate(`/search?q=${encodeURIComponent(trimmed)}`);
    setQuery("");
  }

  return (
    <div className="app">
      <motion.aside
        className={`sidebar${collapsed ? " collapsed" : ""}${sidebarOpen ? " open" : ""}`}
        aria-label="Main navigation"
        initial={{ opacity: 0, x: -24 }}
        animate={{ opacity: 1, x: 0 }}
        transition={{ duration: 0.3, ease: "easeOut" }}
      >
        <div className="sidebar__brand">
          <div className="sidebar__brand-logo">AI</div>
          {!collapsed && <span className="sidebar__brand-text">AI Meeting Assistant</span>}
        </div>

        <nav className="sidebar__nav">
          <div className="sidebar__label">Workspace</div>
          <SidebarLink to="/" end label="Dashboard" icon={<LayoutDashboard size={18} />} collapsed={collapsed} />
          <SidebarLink to="/meetings/new" label="New Meeting" icon={<Upload size={18} />} collapsed={collapsed} />

          <div className="sidebar__label">Explore</div>
          <SidebarLink to="/search" label="Search" icon={<Search size={18} />} collapsed={collapsed} />
          <SidebarLink to="/chat" label="AI Chat" icon={<MessagesSquare size={18} />} collapsed={collapsed} />

          <div className="sidebar__label">Admin</div>
          <SidebarLink to="/users" label="Users" icon={<Users size={18} />} collapsed={collapsed} />
          <SidebarLink to="/settings" label="Settings" icon={<Settings size={18} />} collapsed={collapsed} />
        </nav>

        <div className="sidebar__footer">
          <Link to="/meetings/new" className="sidebar__link btn btn--gradient">
            <Plus size={18} />
            {!collapsed && <span className="sidebar__link-text">New Meeting</span>}
          </Link>
        </div>
      </motion.aside>

      {/* Collapse toggle */}
      <button
        className="sidebar-toggle"
        onClick={() => setCollapsed((v) => !v)}
        aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        aria-expanded={!collapsed}
        title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
      >
        <Menu size={18} />
      </button>

      {/* Mobile overlay */}
      {sidebarOpen && (
        <div
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(11, 15, 26, 0.6)",
            zIndex: 190,
          }}
          onClick={() => setSidebarOpen(false)}
          aria-hidden="true"
        />
      )}

      {/* Main shell */}
      <div className={`app-shell${collapsed ? " sidebar-collapsed" : ""}`}>
        <header className="navbar">
          <h1 className="navbar__title">AI Meeting Assistant</h1>

          <form className="navbar__search" onSubmit={handleGlobalSearch} role="search">
            <Search size={16} />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search meetings, transcripts..."
              aria-label="Search meetings"
            />
          </form>

          <div className="navbar__actions">
            <Link to="/meetings/new" className="btn navbar__start-btn btn--gradient">
              <Video size={16} />
              Start / Join Meeting
            </Link>
            <button
              className="navbar__icon-btn theme-toggle"
              onClick={() => setTheme(resolvedTheme === "dark" ? "light" : "dark")}
              aria-label={resolvedTheme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
              title={resolvedTheme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
            >
              {resolvedTheme === "dark" ? <Sun size={18} /> : <Moon size={18} />}
            </button>
            <button className="navbar__icon-btn" aria-label="Notifications">
              <Bell size={18} />
              <span className="dot" aria-hidden="true" />
            </button>
            <div className="navbar__profile" aria-label="Profile menu">
              <button
                onClick={() => logoutAction.run(() => logout())}
                disabled={logoutAction.pending}
                aria-busy={logoutAction.pending || undefined}
                className="navbar__dropdown-item"
              >
                {logoutAction.pending ? (
                  <span className="spinner btn-spinner" aria-hidden="true" />
                ) : (
                  <LogOut size={16} />
                )}
                <span>{logoutAction.pending ? "Signing out…" : "Logout"}</span>
              </button>
            </div>
          </div>
        </header>

        <main className="app-main">
          <AnimatePresence mode="wait">
            <motion.div
              key={location.pathname}
              initial={{ opacity: 0, y: 10 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -6 }}
              transition={{ duration: 0.22, ease: "easeOut" }}
            >
              <Suspense fallback={<RouteFallback />}>
                <Routes location={location}>
                  <Route path="/login" element={<PublicRoute><Login /></PublicRoute>} />
                  <Route path="/" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
                  <Route path="/meetings/new" element={<ProtectedRoute><NewMeeting /></ProtectedRoute>} />
                  <Route path="/meetings/:id" element={<ProtectedRoute><MeetingDetail /></ProtectedRoute>} />
                  <Route path="/meetings/:id/edit-speakers" element={<ProtectedRoute><EditSpeakers /></ProtectedRoute>} />
                  <Route path="/search" element={<ProtectedRoute><SearchPage /></ProtectedRoute>} />
                  <Route path="/chat" element={<ProtectedRoute><Chat /></ProtectedRoute>} />
                  <Route path="/users" element={<ProtectedRoute><UsersPage /></ProtectedRoute>} />
                  <Route path="/settings" element={<ProtectedRoute><SettingsPage /></ProtectedRoute>} />
                </Routes>
              </Suspense>
            </motion.div>
          </AnimatePresence>
        </main>

        {location.pathname !== "/chat" && (
          <footer className="app-footer">
            © {new Date().getFullYear()} AI Meeting Assistant
          </footer>
        )}
      </div>
    </div>
  );
}