import { useEffect, useState } from 'react';

/* ==========================================================================
   Theme (light / dark / system)

   Single source of truth for the app's color theme. The user's choice —
   'light', 'dark' or 'system' — is persisted in localStorage under
   THEME_KEY. When 'system' is active, the theme resolves against the OS
   `prefers-color-scheme` setting and live-updates if the OS theme changes
   while the app is open.

   The resolved theme ('light' | 'dark') is applied to
   <html data-theme="...">, which the stylesheet switches on.

   Multiple components can call useTheme() at once (navbar toggle +
   Settings page toggle): each one broadcasts changes via a window
   CustomEvent so every mounted consumer stays in sync without prop
   drilling or a context provider.
   ========================================================================== */

export type ThemePreference = 'light' | 'dark' | 'system';

/** The concrete theme that is applied to the document. */
export type Theme = 'light' | 'dark';

export const THEME_KEY = 'ai-meeting-assistant-theme';

/** Custom event name used to keep all mounted theme consumers in sync. */
const THEME_CHANGE_EVENT = 'ama:theme-change';

const DARK_QUERY = '(prefers-color-scheme: dark)';

export function systemPrefersDark(): boolean {
  return window.matchMedia(DARK_QUERY).matches;
}

export function getInitialPreference(): ThemePreference {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'light' || saved === 'dark' || saved === 'system') return saved;
  } catch {
    /* localStorage unavailable */
  }
  return 'system';
}

/** Resolve a preference into the concrete theme that should be applied. */
export function resolveTheme(preference: ThemePreference): Theme {
  if (preference === 'system') return systemPrefersDark() ? 'dark' : 'light';
  return preference;
}

export function applyTheme(preference: ThemePreference) {
  const theme = resolveTheme(preference);
  document.documentElement.setAttribute('data-theme', theme);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.setAttribute('content', theme === 'dark' ? '#0b0f1a' : '#f6f8fb');
  }
}

export function useTheme(): [
  ThemePreference,
  Theme,
  (preference: ThemePreference) => void,
] {
  const [preference, setPreference] = useState<ThemePreference>(getInitialPreference);
  const [resolved, setResolved] = useState<Theme>(() => resolveTheme(getInitialPreference()));

  // Apply + persist whenever the preference changes, and broadcast the new
  // value so other mounted components (navbar toggle, settings toggle) can
  // follow.
  useEffect(() => {
    const nextResolved = resolveTheme(preference);
    setResolved(nextResolved);
    applyTheme(preference);
    try {
      localStorage.setItem(THEME_KEY, preference);
    } catch {
      /* localStorage unavailable */
    }
    window.dispatchEvent(
      new CustomEvent<ThemePreference>(THEME_CHANGE_EVENT, { detail: preference }),
    );
  }, [preference]);

  // While in 'system' mode, follow OS theme changes live (e.g. a user
  // flipping Windows dark mode or macOS appearance while the app is open).
  useEffect(() => {
    if (preference !== 'system') return;
    const mq = window.matchMedia(DARK_QUERY);
    const onChange = () => {
      const next = resolveTheme('system');
      setResolved(next);
      applyTheme('system');
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [preference]);

  // Listen for changes made by another component. setPreference with the
  // same value bails out of re-rendering, so the broadcast loop terminates
  // after a single round-trip.
  useEffect(() => {
    const handler = (event: Event) => {
      const next = (event as CustomEvent<ThemePreference>).detail;
      if (next === 'light' || next === 'dark' || next === 'system') {
        setPreference(next);
      }
    };
    window.addEventListener(THEME_CHANGE_EVENT, handler);
    return () => window.removeEventListener(THEME_CHANGE_EVENT, handler);
  }, []);

  return [preference, resolved, setPreference];
}
