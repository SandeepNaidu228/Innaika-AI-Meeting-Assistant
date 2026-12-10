import { useEffect, useState } from 'react';
import { summaryApi } from '../api';
import type { SummaryResponse } from '../types';

interface Props {
  meetingId: string;
  initial: SummaryResponse | null;
  loadStatus: 'ok' | 'not_found' | 'not_ready' | 'unavailable' | 'error';
  loadError?: string;
  onRefresh: () => void;
}

const SectionIcon = {
  overview: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
      <path d="M14 2v6h6" />
      <path d="M16 13H8" />
      <path d="M16 17H8" />
    </svg>
  ),
  decisions: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M9 11l3 3L22 4" />
      <path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11" />
    </svg>
  ),
  points: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="10" />
      <path d="M12 16v-4" />
      <path d="M12 8h.01" />
    </svg>
  ),
  risks: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z" />
      <path d="M12 9v4" />
      <path d="M12 17h.01" />
    </svg>
  ),
  next: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M5 12h14" />
      <path d="m12 5 7 7-7 7" />
    </svg>
  ),
  refresh: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
    </svg>
  ),
};

function Section({
  title,
  icon,
  items,
  badgeClass,
  badgeText,
}: {
  title: string;
  icon: React.ReactNode;
  items: string[] | null | undefined;
  badgeClass: string;
  badgeText: string;
}) {
  if (!items || items.length === 0) {
    return null;
  }
  return (
    <div className="summary-section">
      <div className="summary-section__header">
        <span style={{ color: 'var(--primary)' }}>{icon}</span>
        <span className="summary-section__title">{title}</span>
        <span className={`summary-badge ${badgeClass}`} style={{ marginLeft: 'auto' }}>
          {badgeText} · {items.length}
        </span>
      </div>
      <ul className="summary-section__list">
        {items.map((it, i) => (
          <li key={i}>{it}</li>
        ))}
      </ul>
    </div>
  );
}

function EmptyCard({
  title,
  text,
  actionLabel,
  onAction,
  busy,
}: {
  title: string;
  text: string;
  actionLabel: string;
  onAction: () => void;
  busy: boolean;
}) {
  return (
    <div className="empty-state">
      <div className="empty-state__icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={{ width: 28, height: 28 }}>
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
          <path d="M14 2v6h6" />
          <path d="M16 13H8" />
          <path d="M16 17H8" />
        </svg>
      </div>
      <div className="empty-state__title">{title}</div>
      <p className="empty-state__text">{text}</p>
      <button className="btn" onClick={onAction} disabled={busy}>
        {SectionIcon.refresh}
        {busy ? 'Generating…' : actionLabel}
      </button>
    </div>
  );
}

export function SummaryPanel({
  meetingId,
  initial,
  loadStatus,
  loadError,
  onRefresh,
}: Props) {
  const [summary, setSummary] = useState<SummaryResponse | null>(initial);
  const [regenLoading, setRegenLoading] = useState(false);
  const [regenError, setRegenError] = useState<string | null>(null);

  // Sync external ``initial`` updates (e.g. the meeting detail page
  // polling until the background-generated summary arrives) into local
  // state so the panel re-renders with the fresh content.
  useEffect(() => {
    if (initial) setSummary(initial);
  }, [initial]);

  async function regenerate() {
    setRegenLoading(true);
    setRegenError(null);
    try {
      const fresh = await summaryApi.regenerate(meetingId);
      setSummary(fresh);
      onRefresh();
    } catch (e: any) {
      setRegenError(e?.message ?? 'Failed to regenerate summary');
    } finally {
      setRegenLoading(false);
    }
  }

  if (loadStatus === 'not_ready') {
    return (
      <EmptyCard
        title="Summary not ready"
        text="The meeting has not finished processing yet. The summary will be available once the transcript is ready."
        actionLabel="Check again"
        onAction={onRefresh}
        busy={false}
      />
    );
  }

  if (loadStatus === 'unavailable') {
    return (
      <div>
        <div className="error-banner">
          <strong>LLM service unavailable.</strong> LLM is not reachable.
          Try again later.
        </div>
        <button className="btn" onClick={regenerate} disabled={regenLoading}>
          {SectionIcon.refresh}
          {regenLoading ? 'Retrying…' : 'Retry'}
        </button>
        {regenError && <p className="error-banner" style={{ marginTop: 12 }}>{regenError}</p>}
      </div>
    );
  }

  if (loadStatus === 'error') {
    return (
      <div>
        <div className="error-banner">
          {loadError ?? 'Failed to load the summary.'}
        </div>
        <button className="btn" onClick={onRefresh}>
          {SectionIcon.refresh}
          Retry
        </button>
      </div>
    );
  }

  if (loadStatus === 'not_found' || !summary) {
    return (
      <EmptyCard
        title="No summary yet"
        text="The summary is created automatically once the meeting finishes processing; you can also trigger it manually."
        actionLabel="Generate Summary"
        onAction={regenerate}
        busy={regenLoading}
      />
    );
  }

  return (
    <div>
      {summary.needs_manual_review && (
        <div className="warning-banner">
          <strong>Needs manual review.</strong> The LLM output could not be
          parsed cleanly; the sections below may be incomplete.
        </div>
      )}

      {summary.executive_summary && (
        <div className="summary-section">
          <div className="summary-section__header">
            <span style={{ color: 'var(--primary)' }}>{SectionIcon.overview}</span>
            <span className="summary-section__title">Overview</span>
            <span className="summary-badge summary-badge--blue" style={{ marginLeft: 'auto' }}>
              Executive Summary
            </span>
          </div>
          <div className="summary-section__body">{summary.executive_summary}</div>
        </div>
      )}

      <Section
        title="Key Points"
        icon={SectionIcon.points}
        items={summary.key_points}
        badgeClass="summary-badge--blue"
        badgeText="Points"
      />
      <Section
        title="Decisions"
        icon={SectionIcon.decisions}
        items={summary.decisions}
        badgeClass="summary-badge--green"
        badgeText="Decisions"
      />
      <Section
        title="Risks"
        icon={SectionIcon.risks}
        items={summary.risks}
        badgeClass="summary-badge--red"
        badgeText="Risks"
      />
      <Section
        title="Next Steps"
        icon={SectionIcon.next}
        items={summary.next_steps}
        badgeClass="summary-badge--amber"
        badgeText="Steps"
      />

      <div className="summary-panel__footer">
        <p className="muted summary-panel__meta">
        Model: {summary.model ?? '—'}
        {summary.generated_at && (
          <>
            {' '}
            · Generated: {new Date(summary.generated_at).toLocaleString()}
          </>
        )}
      </p>

        <button
          className="btn btn--secondary"
          onClick={regenerate}
          disabled={regenLoading}
          aria-busy={regenLoading || undefined}
        >
          {regenLoading && <span className="spinner btn-spinner" aria-hidden="true" />}
          {SectionIcon.refresh}
          {regenLoading ? 'Regenerating…' : 'Regenerate'}
        </button>
      </div>
      {regenError && <p className="error-banner" style={{ marginTop: 12 }}>{regenError}</p>}
    </div>
  );
}