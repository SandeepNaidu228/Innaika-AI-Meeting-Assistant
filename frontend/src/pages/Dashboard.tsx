import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { integrationsApi, liveMeetingsApi, meetingsApi } from '../api';
import {
  platformJoinUrl,
  processingStageLabel,
  type LiveMeeting,
  type Meeting,
} from '../types';
import { SearchBar } from '../components/SearchBar';
import { PLATFORM_LABELS, PlatformIcon } from '../components/PlatformIcon';
import { LiveMeetingModal } from '../components/LiveMeetingModal';

const POLL_MS = 5000;
// Dashboard shows the most recent meetings only; "See all" loads the
// rest (in pages, since the API caps each request at 100 items).
const PAGE_SIZE = 20;
const MAX_LIMIT = 100;
// How often the Dashboard re-checks the backend for newly detected
// (ended) platform meetings and refreshes the live list.
const LIVE_LIST_MS = 20_000;
const DETECT_POLL_MS = 60_000;

// Platforms wired into the automatic ended-meeting detection.
const PLATFORMS = ['zoom', 'teams', 'google_meet'] as const;

function isInFlight(m: Meeting) {
  return m.status === 'UPLOADED' || m.status === 'PROCESSING';
}

function formatDuration(seconds: number | null): string {
  if (seconds == null) return '—';
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

const Icons = {
  video: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m22 8-6 4 6 4V8Z" />
      <rect x="2" y="6" width="14" height="12" rx="2" />
    </svg>
  ),
  clock: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="10" />
      <path d="M12 6v6l4 2" />
    </svg>
  ),
  calendar: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3" y="4" width="18" height="18" rx="2" />
      <path d="M16 2v4M8 2v4M3 10h18" />
    </svg>
  ),
  refresh: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
    </svg>
  ),
  check: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 6 9 17l-5-5" />
    </svg>
  ),
  alert: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z" />
      <path d="M12 9v4M12 17h.01" />
    </svg>
  ),
  link: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
      <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
    </svg>
  ),
  plus: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M5 12h14M12 5v14" />
    </svg>
  ),
  trash: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 6h18" />
      <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
      <path d="M10 11v6M14 11v6" />
    </svg>
  ),
  retry: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
      <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16" />
      <path d="M3 21v-5h5" />
    </svg>
  ),
};

export function Dashboard() {
  const navigate = useNavigate();
  const [meetings, setMeetings] = useState<Meeting[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [showAll, setShowAll] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [retryingId, setRetryingId] = useState<string | null>(null);

  const [liveMeetings, setLiveMeetings] = useState<LiveMeeting[]>([]);
  const [selectedLive, setSelectedLive] = useState<LiveMeeting | null>(null);
  // The platform currently being detected (drives the per-button
  // 'Detecting…' label); null when idle.
  const [detecting, setDetecting] = useState<string | null>(null);
  const [configured, setConfigured] = useState<Record<string, boolean>>({});
  // Non-fatal warnings from detection (e.g. a Zoom token whose scopes
  // only allow cloud recordings), shown so an empty section is explained.
  const [detectNotes, setDetectNotes] = useState<string[]>([]);
  // Guards against overlapping detect calls (manual button + the
  // periodic poll), since a slow API response could otherwise overlap
  // with the next tick.
  const detectInFlight = useRef(false);
  // Duplicate-request guards for the per-meeting delete / reprocess actions.
  const deleteInFlight = useRef(false);
  const retryInFlight = useRef(false);
  const listRefreshing = useRef(false);
  const [listLoading, setListLoading] = useState(false);
  const anyConfigured = PLATFORMS.some((p) => configured[p]);

  useEffect(() => {
    refresh('');
    refreshLive();
  }, []);

  // While any meeting is being processed, keep the list fresh so the
  // status pill (UPLOADED -> PROCESSING -> READY/FAILED) updates on its
  // own instead of requiring a manual page refresh.
  const hasInFlight = meetings.some(isInFlight);
  useEffect(() => {
    if (!hasInFlight) return;
    const t = setInterval(() => refresh(query, showAll, { poll: true }), POLL_MS);
    return () => clearInterval(t);
  }, [hasInFlight, query, showAll]);

  // Guards against overlapping/piled-up refreshes: on a slow network the
  // 5s poll used to stack new requests on top of unfinished ones, making
  // small actions feel slower. A poll tick is skipped while a refresh is
  // running; user-initiated refreshes always run and invalidate older
  // in-flight results via the sequence token.
  const refreshSeq = useRef(0);
  const refreshInFlight = useRef(false);

  async function refresh(
    query: string,
    all: boolean = showAll,
    opts: { poll?: boolean } = {},
  ) {
    if (opts.poll && refreshInFlight.current) return; // skip overlapped poll tick
    const seq = ++refreshSeq.current;
    refreshInFlight.current = true;
    setError(null);
    try {
      if (all) {
        // Load every matching meeting, paging past the API's per-request
        // cap so "See all" really shows everything.
        const allItems: Meeting[] = [];
        let offset = 0;
        let total = 0;
        for (;;) {
          const page = await meetingsApi.list({
            q: query || undefined,
            limit: MAX_LIMIT,
            offset,
          }, { force: true });
          if (seq !== refreshSeq.current) return; // stale response — drop it
          allItems.push(...page.items);
          total = page.total;
          if (allItems.length >= total || page.items.length === 0) break;
          offset += page.items.length;
        }
        if (seq !== refreshSeq.current) return;
        setMeetings(allItems);
        setTotal(total);
      } else {
        const data = await meetingsApi.list({
          q: query || undefined,
          limit: PAGE_SIZE,
        }, { force: true });
        if (seq !== refreshSeq.current) return;
        setMeetings(data.items);
        setTotal(data.total);
      }
    } catch (e: any) {
      if (seq !== refreshSeq.current) return;
      setError(e.message ?? 'Failed to load');
    } finally {
      if (seq === refreshSeq.current) setLoading(false);
      refreshInFlight.current = false;
    }
  }

  async function toggleShowAll() {
    if (listRefreshing.current) return; // ignore repeat clicks while loading
    const next = !showAll;
    setShowAll(next);
    listRefreshing.current = true;
    setListLoading(true);
    try {
      await refresh(query, next);
    } finally {
      listRefreshing.current = false;
      setListLoading(false);
    }
  }

  async function handleDelete(m: Meeting) {
    // Duplicate guard: one delete request per meeting at a time; also
    // prevents stacked confirm dialogs from rapid double-clicks.
    if (deleteInFlight.current) return;
    if (!window.confirm(`Delete "${m.title}"? This cannot be undone.`)) return;
    deleteInFlight.current = true;
    setDeletingId(m.id);
    setError(null);
    try {
      await meetingsApi.remove(m.id);
      await refresh(query);
    } catch (e: any) {
      setError(e.message ?? 'Failed to delete meeting');
    } finally {
      deleteInFlight.current = false;
      setDeletingId(null);
    }
  }

  async function handleRetry(m: Meeting) {
    if (retryInFlight.current) return;
    if (
      !window.confirm(
        `Reprocess "${m.title}" from scratch? This re-runs transcription, speaker identification, summary, action items and everything else.`,
      )
    ) {
      return;
    }
    retryInFlight.current = true;
    setRetryingId(m.id);
    setError(null);
    try {
      await meetingsApi.reprocess(m.id, true);
      await refresh(query);
    } catch (e: any) {
      setError(e.message ?? 'Failed to start reprocessing');
    } finally {
      retryInFlight.current = false;
      setRetryingId(null);
    }
  }

  async function refreshLive() {
    try {
      const items = await liveMeetingsApi.list();
      setLiveMeetings(items);
      setSelectedLive((cur) =>
        cur ? items.find((l) => l.id === cur.id) ?? cur : cur,
      );
    } catch (e: any) {
      // Live meetings are optional; a failure here should not break the
      // dashboard list.
      console.error('Failed to load live meetings', e);
    }
  }

  useEffect(() => {
    let mounted = true;
    let anyReady = false;
    Promise.all(
      PLATFORMS.map((p) =>
        integrationsApi
          .status(p)
          .then((s) => {
            if (s.configured) anyReady = true;
            return [p, s.configured] as const;
          })
          .catch(() => [p, false] as const),
      ),
    ).then((entries) => {
      if (!mounted) return;
      setConfigured(Object.fromEntries(entries));
      // Real meetings that ended while the app was closed pop in
      // right away instead of waiting for the background poll.
      if (anyReady) {
        liveMeetingsApi
          .detect()
          .then((res) => setDetectNotes(res.notes))
          .catch(() => {});
      }
    });
    return () => {
      mounted = false;
    };
  }, []);

  // Keep the live list fresh so a meeting that just ended in Zoom
  // appears without a manual page reload.
  useEffect(() => {
    const t = setInterval(() => refreshLive(), LIVE_LIST_MS);
    return () => clearInterval(t);
  }, []);

  // When a platform is configured, periodically ask the backend to
  // detect ended meetings — the background scheduler is the backstop,
  // this makes ended meetings show up within about a minute.
  useEffect(() => {
    if (!anyConfigured) return;
    const t = setInterval(() => {
      if (detectInFlight.current) return;
      detectInFlight.current = true;
      liveMeetingsApi
        .detect()
        .then((res) => {
          setDetectNotes(res.notes);
          refreshLive();
        })
        .catch(() => {})
        .finally(() => {
          detectInFlight.current = false;
        });
    }, DETECT_POLL_MS);
    return () => clearInterval(t);
  }, [anyConfigured]);

  async function detectMeetings(platform: string) {
    if (detectInFlight.current) return;
    detectInFlight.current = true;
    setDetecting(platform);
    setError(null);
    try {
      const res = await liveMeetingsApi.detect(platform);
      setDetectNotes(res.notes);
      await refreshLive();
      if (res.items.length > 0) {
        setSelectedLive(res.items[0]);
      }
    } catch (e: any) {
      setError(e.message ?? 'Failed to detect meetings');
    } finally {
      setDetecting(null);
      detectInFlight.current = false;
    }
  }

  function handleUploaded(meetingId: string) {
    setSelectedLive(null);
    navigate(`/meetings/${meetingId}`);
  }

  const activeLive = liveMeetings.filter((l) => l.status !== 'UPLOADED');

  const inFlight = meetings.filter(isInFlight).length;
  const readyCount = meetings.filter((m) => m.status === 'READY').length;
  const failedCount = meetings.filter((m) => m.status === 'FAILED').length;

  return (
    <div className="fade-in-up">
      {/* Standard page header */}
      <div className="page-header">
        <div>
          <h1 className="page-header__title">Dashboard</h1>
          <p className="page-header__subtitle">
            Upload recordings, track AI processing, and surface meetings from
            Zoom, Teams &amp; Google Meet — summaries, action items and
            transcripts are generated automatically.
          </p>
        </div>
        <div className="page-header__actions">
          <Link to="/meetings/new" className="btn">
            {Icons.plus}
            New Meeting
          </Link>
        </div>
      </div>

      {/* Stat cards */}
      <div className="stat-grid">
        <div className="stat-card">
          <div className="stat-card__icon stat-card__icon--blue">{Icons.video}</div>
          <div>
            <div className="stat-card__value">{total}</div>
            <div className="stat-card__label">Total meetings</div>
          </div>
        </div>
        <div className="stat-card">
          <div className="stat-card__icon stat-card__icon--amber">{Icons.refresh}</div>
          <div>
            <div className="stat-card__value">{inFlight}</div>
            <div className="stat-card__label">Processing now</div>
          </div>
        </div>
        <div className="stat-card">
          <div className="stat-card__icon stat-card__icon--green">{Icons.check}</div>
          <div>
            <div className="stat-card__value">{readyCount}</div>
            <div className="stat-card__label">Ready</div>
          </div>
        </div>
        <div className="stat-card">
          <div className="stat-card__icon stat-card__icon--red">{Icons.alert}</div>
          <div>
            <div className="stat-card__value">{failedCount}</div>
            <div className="stat-card__label">Failed</div>
          </div>
        </div>
      </div>

      {/* Platform detection */}
      <div className="card platform-card">
        <div className="row wrap" style={{ gap: '0.5rem', justifyContent: 'space-between' }}>
          <div className="row" style={{ gap: '0.5rem', flexWrap: 'wrap' }}>
            {PLATFORMS.map((p) =>
              configured[p] ? (
                <button
                  key={p}
                  className="btn"
                  title={`Check ${PLATFORM_LABELS[p]} for meetings that ended and bring them into this app`}
                  onClick={() => detectMeetings(p)}
                  disabled={detecting !== null}
                >
                  <PlatformIcon platform={p} />
                  {detecting === p
                    ? 'Detecting…'
                    : `Detect ${PLATFORM_LABELS[p]} meetings`}
                </button>
              ) : (
                <button
                  key={p}
                  className="btn btn--ghost"
                  title={`${PLATFORM_LABELS[p]} is not configured yet — open Settings to add its API keys`}
                  onClick={() => navigate('/settings')}
                >
                  <PlatformIcon platform={p} />
                  Set up {PLATFORM_LABELS[p]}
                </button>
              ),
            )}
          </div>
        </div>
        <p className="muted platform-hint" style={{ marginTop: 12, maxWidth: 720 }}>
          Meetings you hold in Zoom, Microsoft Teams or Google Meet appear here
          automatically after they end — their real id, topic, host, times and
          participants are pulled from each platform's API (no meeting id
          needed). Click a meeting card below to upload the recorded video and
          process it.
          {!anyConfigured &&
            ' Add your API keys in Settings to enable automatic detection.'}
        </p>
      </div>

      {activeLive.length > 0 && (
        <div className="live-meetings">
          <div className="live-meetings__heading">Live meetings</div>
          {activeLive.map((live) => (
            <div
              key={live.id}
              className="live-card"
              onClick={() => setSelectedLive(live)}
              title={`Open details for meeting ${live.meeting_number}`}
            >
              <div className="live-card__icon">
                <PlatformIcon platform={live.platform} size={18} />
              </div>
              <div className="live-card__body">
                <div className="live-card__number">{live.meeting_number}</div>
                <div className="live-card__topic">
                  {live.topic} · Hosted by {live.host_name}
                </div>
              </div>
              <span className={`status-pill ${live.status}`}>{live.status}</span>
            </div>
          ))}
        </div>
      )}

      {detectNotes.length > 0 && (
        <div className="warning-banner" style={{ marginBottom: '1rem' }}>
          {detectNotes.map((n) => (
            <div key={n}>{n}</div>
          ))}
        </div>
      )}

      {error && <div className="error-banner">{error}</div>}

      {/* Meetings */}
      <div className="card" style={{ padding: 0, overflow: 'hidden' }}>
        <div
          style={{
            padding: '20px 24px',
            borderBottom: '1px solid var(--border)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 16,
            flexWrap: 'wrap',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, flex: 1, minWidth: 220 }}>
            <h2 style={{ margin: 0, fontSize: 'var(--text-lg)' }}>Meetings</h2>
            <span className="muted">({total})</span>
            {hasInFlight && (
              <span className="stage-badge">
                <span className="stage-tracker__dot" aria-hidden="true" />
                Processing…
              </span>
            )}
          </div>
          <div style={{ minWidth: 220, flex: 1 }}>
            <SearchBar
              onSearch={(q) => {
                setQuery(q);
                refresh(q);
              }}
              placeholder="Filter by title..."
            />
          </div>
        </div>

        {loading ? (
          <div style={{ padding: 24 }}>
            <div className="skeleton skeleton--card" />
            <div className="skeleton skeleton--card" style={{ marginTop: 12 }} />
          </div>
        ) : meetings.length === 0 ? (
          <div className="empty-state" style={{ border: 'none', borderRadius: 0 }}>
            <div className="empty-state__icon">{Icons.video}</div>
            <div className="empty-state__title">No meetings yet</div>
            <p className="empty-state__text">
              Upload your first recording to generate a transcript, summary and
              action items automatically.
            </p>
            <Link to="/meetings/new" className="btn">
              {Icons.plus}
              Upload a recording
            </Link>
          </div>
        ) : (
          <div className="meeting-list" style={{ padding: 12 }}>
            {meetings.map((m) => {
              const joinUrl = platformJoinUrl(m);
              return (
                <div
                  key={m.id}
                  className="meeting-row"
                  role="link"
                  tabIndex={0}
                  aria-label={`Open ${m.title}`}
                  onClick={() => navigate(`/meetings/${m.id}`)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      navigate(`/meetings/${m.id}`);
                    }
                  }}
                >
                  <div className="meeting-row__icon">{Icons.video}</div>
                  <div className="meeting-row__content">
                    <Link to={`/meetings/${m.id}`} className="meeting-row__title">
                      {m.title}
                    </Link>
                    <div className="meeting-row__meta">
                      <span className="meeting-row__meta-item">
                        {Icons.calendar}
                        {new Date(m.created_at).toLocaleDateString(undefined, {
                          month: 'short',
                          day: 'numeric',
                          year: 'numeric',
                        })}
                      </span>
                      <span className="meeting-row__meta-item">
                        {Icons.clock}
                        {formatDuration(m.duration_seconds)}
                      </span>
                      {m.source && m.source !== 'UPLOAD' && (
                        <span className="meeting-row__meta-item">
                          {Icons.link}
                          {m.source}
                        </span>
                      )}
                      {m.external_meeting_id && (
                        <span className="meeting-row__meta-item">
                          {Icons.link}
                          {m.external_meeting_id}
                          {joinUrl && (
                            <a
                              href={joinUrl}
                              target="_blank"
                              rel="noreferrer"
                              onClick={(e) => e.stopPropagation()}
                              style={{ color: 'var(--primary)', fontWeight: 500 }}
                            >
                              Join ↗
                            </a>
                          )}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="meeting-row__side">
                    {isInFlight(m) && m.processing_stage && (
                      <span className="stage-badge">
                        {processingStageLabel(m.processing_stage)}
                      </span>
                    )}
                    <span className={`status-pill ${m.status}`}>{m.status}</span>
                    <button
                      className="meeting-row__delete"
                      aria-label={`Reprocess ${m.title} from scratch`}
                      title="Reprocess from scratch"
                      disabled={retryingId === m.id || isInFlight(m)}
                      aria-busy={retryingId === m.id || undefined}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleRetry(m);
                      }}
                    >
                      {retryingId === m.id ? (
                        <span className="spinner" aria-hidden="true" />
                      ) : (
                        Icons.retry
                      )}
                    </button>
                    <button
                      className="meeting-row__delete"
                      aria-label={`Delete ${m.title}`}
                      title="Delete meeting"
                      disabled={deletingId === m.id}
                      aria-busy={deletingId === m.id || undefined}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleDelete(m);
                      }}
                    >
                      {deletingId === m.id ? (
                        <span className="spinner" aria-hidden="true" />
                      ) : (
                        Icons.trash
                      )}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {!loading && meetings.length > 0 && total > PAGE_SIZE && (
          <div
            style={{
              padding: '14px 24px',
              borderTop: '1px solid var(--border)',
              textAlign: 'center',
            }}
          >
            {showAll ? (
              <>
                <span className="muted">Showing all {total} meetings.</span>{' '}
                <button
                  className="btn btn--ghost"
                  onClick={toggleShowAll}
                  disabled={listLoading}
                  aria-busy={listLoading || undefined}
                >
                  {listLoading && <span className="spinner btn-spinner" aria-hidden="true" />}
                  {listLoading ? 'Loading…' : `Show recent ${PAGE_SIZE}`}
                </button>
              </>
            ) : (
              <button
                className="btn"
                onClick={toggleShowAll}
                disabled={listLoading}
                aria-busy={listLoading || undefined}
              >
                {listLoading && <span className="spinner btn-spinner" aria-hidden="true" />}
                {listLoading ? 'Loading…' : `See all ${total} meetings`}
              </button>
            )}
          </div>
        )}
      </div>

      {selectedLive && (
        <LiveMeetingModal
          live={selectedLive}
          onClose={() => setSelectedLive(null)}
          onUpdated={(live) => {
            setSelectedLive(live);
            refreshLive();
          }}
          onUploaded={handleUploaded}
        />
      )}
    </div>
  );
}
