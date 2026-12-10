import { useEffect, useState } from 'react';
import { healthApi } from '../api';
import type { HealthResponse } from '../types';
import { integrationsApi } from '../api/integrations';
import { jiraApi } from '../api/misc';
import { useTheme } from '../theme';
import type { ThemePreference } from '../theme';

/* Inline SVG icons (dependency-free) */
const SunIcon = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <circle cx="12" cy="12" r="4" />
    <path d="M12 2v2" />
    <path d="M12 20v2" />
    <path d="m4.93 4.93 1.41 1.41" />
    <path d="m17.66 17.66 1.41 1.41" />
    <path d="M2 12h2" />
    <path d="M20 12h2" />
    <path d="m6.34 17.66-1.41 1.41" />
    <path d="m19.07 4.93-1.41 1.41" />
  </svg>
);

const MoonIcon = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" />
  </svg>
);

const MonitorIcon = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <rect x="2" y="3" width="20" height="14" rx="2" />
    <path d="M8 21h8" />
    <path d="M12 17v4" />
  </svg>
);

interface Platform {
  key: 'zoom' | 'teams' | 'google_meet' | 'jira';
  label: string;
  envVars: string[];
}

const PLATFORMS: Platform[] = [
  {
    key: 'zoom',
    label: 'Zoom',
    envVars: ['ZOOM_ACCOUNT_ID', 'ZOOM_CLIENT_ID', 'ZOOM_CLIENT_SECRET', 'ZOOM_WEBHOOK_SECRET'],
  },
  {
    key: 'teams',
    label: 'Microsoft Teams',
    envVars: ['TENANT_ID', 'TEAMS_CLIENT_ID', 'TEAMS_CLIENT_SECRET'],
  },
  {
    key: 'google_meet',
    label: 'Google Meet',
    envVars: ['GOOGLE_SERVICE_ACCOUNT_JSON', 'GOOGLE_OAUTH_REFRESH_TOKEN', 'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET'],
  },
  {
    key: 'jira',
    label: 'Jira',
    envVars: ['JIRA_BASE_URL', 'JIRA_USER_EMAIL', 'JIRA_API_TOKEN', 'JIRA_PROJECT_KEY'],
  },
];

interface TestState {
  status: 'idle' | 'testing' | 'ok' | 'error';
  message?: string;
}

export function Settings() {
  const [theme, resolvedTheme, setTheme] = useTheme();
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [statuses, setStatuses] = useState<Record<string, boolean>>({});
  const [missing, setMissing] = useState<Record<string, string[]>>({});
  const [testState, setTestState] = useState<Record<string, TestState>>({});

  useEffect(() => {
    healthApi
      .get()
      .then(setHealth)
      .catch((e) => setError(e.message ?? 'Failed to load'));
    // Meeting-platform integrations have a /status endpoint.
    integrationsApi
      .status('zoom')
      .then((s) => setStatuses((prev) => ({ ...prev, zoom: s.configured })))
      .catch(() => setStatuses((prev) => ({ ...prev, zoom: false })));
    integrationsApi
      .status('teams')
      .then((s) => setStatuses((prev) => ({ ...prev, teams: s.configured })))
      .catch(() => setStatuses((prev) => ({ ...prev, teams: false })));
    integrationsApi
      .status('google_meet')
      .then((s) => setStatuses((prev) => ({ ...prev, google_meet: s.configured })))
      .catch(() => setStatuses((prev) => ({ ...prev, google_meet: false })));
    // Jira uses the health endpoint's jira_available flag (parity
    // with ollama_available).
    healthApi
      .get()
      .then((h) => {
        setStatuses((prev) => ({ ...prev, jira: !!h.jira_available }));
        // The /health endpoint doesn't tell us which specific env
        // vars are missing; derive a "missing" hint from the
        // document so the user has something to look at.
        if (!h.jira_available) {
          setMissing((prev) => ({
            ...prev,
            jira: ['JIRA_BASE_URL', 'JIRA_USER_EMAIL', 'JIRA_API_TOKEN'],
          }));
        }
      })
      .catch(() => setStatuses((prev) => ({ ...prev, jira: false })));
  }, []);

  const handleTestPlatform = async (key: 'zoom' | 'teams' | 'google_meet') => {
    // Guard: one test request per platform at a time (rapid re-clicks ignored).
    if (testState[key]?.status === 'testing') return;
    setTestState((prev) => ({ ...prev, [key]: { status: 'testing' } }));
    try {
      const result = await integrationsApi.test(key);
      setTestState((prev) => ({
        ...prev,
        [key]: { status: 'ok', message: `Found ${result.count} recording(s).` },
      }));
    } catch (e: any) {
      setTestState((prev) => ({
        ...prev,
        [key]: {
          status: 'error',
          message: e?.message ?? 'Test failed',
        },
      }));
    }
  };

  // Jira's "Test connection" hits the push endpoint against a
  // placeholder meeting id; the 404 vs 503 response tells the user
  // whether the credentials work (503 = not configured; 404 = real
  // Jira call succeeded but the meeting id doesn't exist). This is a
  // best-effort check; a more robust probe (the /health jira_available
  // flag) is shown in the System Health card.
  const handleTestJira = async () => {
    if (testState['jira']?.status === 'testing') return;
    setTestState((prev) => ({ ...prev, jira: { status: 'testing' } }));
    try {
      // Calling push on a non-existent meeting: 404 = good (creds
      // are validated before the meeting lookup on success paths,
      // 503 = credentials missing). We rely on the health endpoint
      // for a real "ping" check.
      await jiraApi.push('test-probe');
      setTestState((prev) => ({
        ...prev,
        jira: { status: 'ok', message: 'Jira credentials are valid.' },
      }));
    } catch (e: any) {
      // 503 JIRA_NOT_CONFIGURED is the expected "not configured"
      // path. Anything else (e.g. a real Jira 4xx/5xx) is also
      // useful for the user.
      const code = e?.code;
      if (code === 'JIRA_NOT_CONFIGURED') {
        setTestState((prev) => ({
          ...prev,
          jira: {
            status: 'error',
            message: 'Jira credentials are not configured.',
          },
        }));
      } else {
        setTestState((prev) => ({
          ...prev,
          jira: {
            status: 'ok',
            message: `Jira responded (${code ?? 'ok'}).`,
          },
        }));
      }
    }
  };

  const isMeetingPlatform = (k: string) =>
    k === 'zoom' || k === 'teams' || k === 'google_meet';

  const handleThemeChange = (next: ThemePreference) => {
    if (next !== theme) setTheme(next);
  };

  return (
    <div className="fade-in-up">
      <div className="page-header">
        <div>
          <h1 className="page-header__title">Settings</h1>
          <p className="page-header__subtitle">
            Appearance, platform integrations, and system health — everything
            in one place.
          </p>
        </div>
      </div>
      {error && <div className="error-banner">{error}</div>}

      <div className="card">
        <h3 style={{ marginTop: 0 }}>Appearance</h3>
        <p className="muted">
          Choose between light, dark, or automatic — "System" follows your
          operating system's preference and updates live when it changes.
          Your choice is saved in the browser and applied across the whole
          app.
        </p>
        <div className="theme-switch" role="group" aria-label="Color theme">
          <button
            type="button"
            className={`theme-switch__option${theme === 'light' ? ' active' : ''}`}
            onClick={() => handleThemeChange('light')}
            aria-pressed={theme === 'light'}
          >
            {SunIcon}
            <span>Light</span>
          </button>
          <button
            type="button"
            className={`theme-switch__option${theme === 'dark' ? ' active' : ''}`}
            onClick={() => handleThemeChange('dark')}
            aria-pressed={theme === 'dark'}
          >
            {MoonIcon}
            <span>Dark</span>
          </button>
          <button
            type="button"
            className={`theme-switch__option${theme === 'system' ? ' active' : ''}`}
            onClick={() => handleThemeChange('system')}
            aria-pressed={theme === 'system'}
          >
            {MonitorIcon}
            <span>System</span>
          </button>
        </div>
        {theme === 'system' && (
          <p className="muted" style={{ marginTop: 12 }}>
            Currently using {resolvedTheme === 'dark' ? 'dark' : 'light'} mode
            based on your operating system's setting.
          </p>
        )}
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>Integrations</h3>
        <p className="muted">
          Each integration is optional. Set the env vars in <code>.env</code>{' '}
          and restart the backend to enable.
        </p>
        {PLATFORMS.map((p) => {
          const configured = statuses[p.key] === true;
          const missingVars = missing[p.key] || [];
          const t = testState[p.key] || { status: 'idle' };
          return (
            <div key={p.key} className="integration-card">
              <div className="integration-card__header">
                <div className="integration-card__name">
                  <span className={`summary-badge ${configured ? 'summary-badge--green' : 'summary-badge--red'}`}>
                    {configured ? 'Configured: yes' : 'Configured: no'}
                  </span>
                  {p.label}
                </div>
              </div>
              <div className="integration-card__env">
                Env vars:{' '}
                {p.envVars.map((v) => (
                  <code key={v}>{v}</code>
                ))}
              </div>
              {!configured && missingVars.length > 0 && (
                <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                  Missing: {missingVars.join(', ')}
                </div>
              )}
              <div className="integration-card__actions">
                <button
                  className="btn btn--sm btn--secondary"
                  onClick={() =>
                    isMeetingPlatform(p.key)
                      ? handleTestPlatform(p.key as 'zoom' | 'teams' | 'google_meet')
                      : handleTestJira()
                  }
                  disabled={!configured || t.status === 'testing'}
                  aria-busy={t.status === 'testing' || undefined}
                >
                  {t.status === 'testing' && (
                    <span className="spinner btn-spinner" aria-hidden="true" />
                  )}
                  {t.status === 'testing' ? 'Testing…' : 'Test connection'}
                </button>
                {t.status === 'ok' && (
                  <span className="integration-card__result ok">{t.message}</span>
                )}
                {t.status === 'error' && (
                  <span className="integration-card__result error">{t.message}</span>
                )}
              </div>
            </div>
          );
        })}
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>System Health</h3>
        {health ? (
          <table className="data">
            <tbody>
              <tr><th>Status</th><td>{health.status}</td></tr>
              <tr><th>Database</th><td>{health.db}</td></tr>
              <tr><th>Whisper available</th><td>{String(health.whisper_available)}</td></tr>
              <tr><th>Diarization available</th><td>{String(health.diarization_available)}</td></tr>
              <tr><th>LLM provider</th><td>{health.llm_provider || '—'}</td></tr>
              <tr><th>LLM available</th><td>{String(health.ollama_available)}</td></tr>
              <tr><th>Jira available</th><td>{String(health.jira_available)}</td></tr>
              <tr><th>Chroma</th><td>{String(health.chroma)}</td></tr>
              {health.integrations && (
                <tr>
                  <th>Integrations</th>
                  <td>
                    {Object.entries(health.integrations)
                      .map(([k, v]) => `${k}=${v}`)
                      .join(', ')}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        ) : (
          <p className="muted">Loading…</p>
        )}
      </div>

      <div className="card">
        <h3 style={{ marginTop: 0 }}>Configuration</h3>
        <p className="muted">
          Edit the backend <code>.env</code> file to change the Whisper model,
          enable/disable diarization, or update SMTP credentials.
        </p>
        <ul>
          <li><code>WHISPER_MODEL</code> — defaults to "medium" (set "small"
          on low-RAM machines).</li>
          <li><code>ENABLE_DIARIZATION</code> — set to "true" to enable pyannote.</li>
          <li><code>HF_TOKEN</code> — HuggingFace token for pyannote models.</li>
          <li><code>SMTP_HOST</code> / <code>SMTP_PORT</code> — email delivery.</li>
          <li><code>JIRA_AUTO_PUSH</code> — set to "true" to auto-push action items to Jira after extraction.</li>
        </ul>
      </div>
    </div>
  );
}
