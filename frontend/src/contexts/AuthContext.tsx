import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { apiClient } from '../api/client';

export interface AuthState {
  authenticated: boolean;
  username: string | null;
  loading: boolean;
  error: string | null;
}

interface AuthContextValue extends AuthState {
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  clearError: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

const SESSION_COOKIE_NAME = 'ama_session';

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<AuthState>({
    authenticated: false,
    username: null,
    loading: true,
    error: null,
  });
  const navigate = useNavigate();
  // Guards against a duplicate POST /auth/login from a rapid double-click
  // or Enter-spam: the ref is checked synchronously, before any re-render.
  const loginInFlight = useRef(false);
  const logoutInFlight = useRef(false);

  const checkAuth = useCallback(async () => {
    try {
      const res = await apiClient.get('/auth/check');
      const data = res.data;
      if (data.authenticated) {
        setState({ authenticated: true, username: data.username ?? null, loading: false, error: null });
      } else {
        setState({ authenticated: false, username: null, loading: false, error: null });
      }
    } catch {
      // If the check endpoint itself fails (e.g. network error), treat as unauthenticated.
      setState({ authenticated: false, username: null, loading: false, error: null });
    }
  }, []);

  useEffect(() => {
    checkAuth();
  }, [checkAuth]);

  const login = useCallback(
    async (username: string, password: string) => {
      // Ignore re-entrant calls while the login request is in flight —
      // a rapid double-click must produce exactly one POST /auth/login.
      if (loginInFlight.current) return;
      loginInFlight.current = true;
      setState((s) => ({ ...s, loading: true, error: null }));
      try {
        const res = await apiClient.post(
          '/auth/login',
          { username, password },
          { withCredentials: true },
        );
        const data = res.data;
        if (data.authenticated) {
          setState({ authenticated: true, username: data.username ?? username, loading: false, error: null });
          navigate('/');
        } else {
          setState({ authenticated: false, username: null, loading: false, error: 'Invalid credentials' });
        }
      } catch (err: any) {
        const message = err?.status === 401 ? 'Invalid username or password' : (err?.message || 'Login failed');
        setState({ authenticated: false, username: null, loading: false, error: message });
      } finally {
        // Always allow retrying, even after a failed request.
        loginInFlight.current = false;
      }
    },
    [navigate],
  );

  const logout = useCallback(async () => {
    // Guard duplicate POST /auth/logout calls from repeat clicks.
    if (logoutInFlight.current) return;
    logoutInFlight.current = true;
    try {
      await apiClient.post('/auth/logout', {}, { withCredentials: true });
    } catch {
      // Even if the logout request fails, clear local state.
    }
    logoutInFlight.current = false;
    setState({ authenticated: false, username: null, loading: false, error: null });
    navigate('/login');
  }, [navigate]);

  const clearError = useCallback(() => {
    setState((s) => ({ ...s, error: null }));
  }, []);

  return (
    <AuthContext.Provider
      value={{ ...state, login, logout, clearError }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return ctx;
}

/** True if the browser currently holds a valid session cookie. */
export function hasSessionCookie(): boolean {
  return typeof document !== 'undefined' && document.cookie.includes(`${SESSION_COOKIE_NAME}=`) && document.cookie.includes(`${SESSION_COOKIE_NAME}=;`) === false;
}