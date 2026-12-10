import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useParams } from 'react-router-dom';
import { usePendingAction } from '../hooks/usePending';
import {
  meetingsApi,
  participantsApi,
  summaryApi,
  actionItemsApi,
  jiraApi,
  emailApi,
  chatApi,
  jobsApi,
} from '../api';
import {
  platformJoinUrl,
  processingStageLabel,
  type Meeting,
  type Segment,
  type Participant,
  type SummaryResponse,
  type ActionItem,
  type ActionItemListResponse,
  type JiraLink,
  type JiraLinkListResponse,
  type EmailResponse,
  type ChatResponse,
  type JobRun,
} from '../types';
import { AudioPlayer } from '../components/AudioPlayer';
import { TranscriptList } from '../components/TranscriptList';
import { ParticipantList } from '../components/ParticipantList';
import { NotificationList } from '../components/NotificationList';
import { SummaryPanel } from '../components/SummaryPanel';
import { ActionItemsPanel } from '../components/ActionItemsPanel';
import { CitationList } from '../components/CitationList';
import { Markdown } from '../components/Markdown';

type Tab = 'transcript' | 'summary' | 'actions' | 'jira' | 'email' | 'chat' | 'jobs';

/**
 * Ordered pipeline steps shown while the meeting is being processed.
 * The step whose ``stage`` matches the backend's current
 * ``processing_stage`` is the active one; earlier steps are marked
 * done, later ones pending.
 */
/* Small inline icons consistent with the app's stroke weight. */
const ICONS = {
  calendar: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3" y="4" width="18" height="18" rx="2" />
      <path d="M16 2v4" />
      <path d="M8 2v4" />
      <path d="M3 10h18" />
    </svg>
  ),
  clock: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="10" />
      <path d="M12 6v6l4 2" />
    </svg>
  ),
  users: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" />
      <circle cx="9" cy="7" r="4" />
      <path d="M23 21v-2a4 4 0 0 0-3-3.87" />
      <path d="M16 3.13a4 4 0 0 1 0 7.75" />
    </svg>
  ),
};

/** First letters of the participant's name, for avatar circles. */
function attendeeInitials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return '?';
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

const PIPELINE_STEPS: { stage: string | null; label: string }[] = [
  { stage: null, label: 'Upload' },
  { stage: 'TRANSCRIBING', label: 'Transcription' },
  { stage: 'TRANSCRIBING_AND_DIARIZING', label: 'Speaker diarization' },
  { stage: 'GENERATING_SUMMARY', label: 'AI summary' },
  { stage: 'EXTRACTING_ACTION_ITEMS', label: 'Action items' },
  { stage: 'CREATING_JIRA_TICKETS', label: 'Jira tickets' },
  { stage: 'SENDING_EMAIL', label: 'Email delivery' },
  { stage: 'INDEXING_FOR_SEARCH', label: 'Indexing for search' },
];

/**
 * Permanent pipeline progress list for a meeting.
 *
 * Always rendered so the user can see where the meeting is:
 *
 * - **UPLOADED/PROCESSING**: the current stage is the active one
 *   (spinner), steps before it are done, the rest are pending.
 * - **READY**: the meeting is done — every step is marked finished.
 *   If a post-READY hook (summary, action items, Jira, indexing, email)
 *   is still running in the background, a small note says which one
 *   instead of the misleading "Processing…" header.
 * - **FAILED**: the stage the backend preserved is shown in red as the
 *   failure point; earlier steps are done, later ones never ran.
 */
function ProcessingTracker({
  stage,
  status,
  error,
}: {
  stage: string | null;
  status: Meeting['status'];
  error: string | null;
}) {
  const failed = status === 'FAILED';
  // The meeting is fully processed once it is READY; background hooks
  // (summary, action items, Jira, indexing, email) may still be running
  // and are surfaced as a small note instead of a "Processing" header.
  const allDone = status === 'READY';
  const activeIdx = PIPELINE_STEPS.findIndex((s) => s.stage === stage);

  let current: ReactNode;
  if (failed) {
    current = (
      <>
        <span className="stage-tracker__status-icon stage-tracker__status-icon--failed" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M18 6 6 18" />
            <path d="m6 6 12 12" />
          </svg>
        </span>
        <strong>
          {activeIdx >= 0
            ? `Processing failed at ${PIPELINE_STEPS[activeIdx].label}`
            : 'Processing failed'}
        </strong>
        {error && <span className="stage-tracker__error">{error}</span>}
      </>
    );
  } else if (allDone) {
    current = (
      <>
        <span className="stage-tracker__status-icon stage-tracker__status-icon--done" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
            <path d="M20 6 9 17l-5-5" />
          </svg>
        </span>
        <strong>Processing complete</strong>
        <span className="muted">— all steps finished</span>
      </>
    );
  } else {
    current = (
      <>
        <span className="spinner" aria-hidden="true" />
        <strong>{processingStageLabel(stage)}</strong>
        <span className="muted">— this usually takes a few minutes</span>
      </>
    );
  }

  return (
    <div className="stage-tracker" role="status" aria-live="polite">
      <div className="stage-tracker__current">{current}</div>
      {allDone && activeIdx >= 0 && (
        <div className="stage-tracker__note">
          Still working in the background: {PIPELINE_STEPS[activeIdx].label}…
        </div>
      )}
      <ol className="stage-tracker__steps">
        {PIPELINE_STEPS.map((step, i) => {
          let cls = '';
          if (failed) {
            if (activeIdx >= 0 && i === activeIdx) cls = 'failed';
            else if (activeIdx >= 0 && i < activeIdx) cls = 'done';
            else if (activeIdx < 0 && i === 0) cls = 'done'; // upload completed
          } else if (allDone) {
            cls = 'done'; // every step finished
          } else if (activeIdx >= 0) {
            if (i < activeIdx) cls = 'done';
            else if (i === activeIdx) cls = 'active';
          } else if (i === 0) {
            cls = 'done'; // upload done, pipeline not started yet
          }
          return (
            <li key={step.stage ?? 'upload'} className={cls}>
              <span className="stage-tracker__dot" aria-hidden="true" />
              {step.label}
            </li>
          );
        })}
      </ol>
    </div>
  );
}

export function MeetingDetail() {
  const { id } = useParams<{ id: string }>();
  const [meeting, setMeeting] = useState<Meeting | null>(null);
  const [segments, setSegments] = useState<Segment[]>([]);
  const [participants, setParticipants] = useState<Participant[]>([]);
  const [tab, setTab] = useState<Tab>('transcript');
  const [error, setError] = useState<string | null>(null);

  const [summary, setSummary] = useState<SummaryResponse | null>(null);
  const [summaryStatus, setSummaryStatus] = useState<
    'ok' | 'not_found' | 'not_ready' | 'unavailable' | 'error'
  >('ok');
  const [summaryError, setSummaryError] = useState<string | undefined>(undefined);
  const [actions, setActions] = useState<ActionItem[] | null>(null);
  const [actionsStatus, setActionsStatus] = useState<
    'ok' | 'not_ready' | 'unavailable' | 'error'
  >('ok');
  const [actionsError, setActionsError] = useState<string | undefined>(undefined);
  const [jiraLinks, setJiraLinks] = useState<JiraLink[] | null>(null);
  const [jiraLinksError, setJiraLinksError] = useState<string | null>(null);
  const [emailResult, setEmailResult] = useState<EmailResponse | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  // Pending/error tracking for the "Send Email" action (duplicate-send guard).
  const emailAction = usePendingAction();
  // Guards against tab-switch spam firing overlapping tab data loads.
  const tabLoadInFlight = useRef(false);
  const [chatResult, setChatResult] = useState<ChatResponse | null>(null);
  const [jobs, setJobs] = useState<JobRun[]>([]);
  const [question, setQuestion] = useState('');
  const [transcriptQuery, setTranscriptQuery] = useState('');
  const [copied, setCopied] = useState(false);
  // AI Chat (meeting-scoped RAG) UI state.
  const [chatLoading, setChatLoading] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  /** speaker_label the chat is scoped to (null = the entire meeting). */
  const [selectedSpeaker, setSelectedSpeaker] = useState<string | null>(null);

  // Total distinct speakers detected — derived from the transcript
  // segments actually shown, so the "Total Speakers" header always tracks
  // the diarization result. Previously this came from a separate
  // ``speakersApi.list`` call that only ran while polling, which left the
  // count stale once the meeting finished processing (or after a
  // re-diarize / transcript edit changed the segments out of band).
  const speakerCount = useMemo(
    () => new Set(segments.map((s) => s.speaker_label).filter(Boolean)).size,
    [segments],
  );

  /** Distinct speaker labels detected in the transcript (sorted). */
  const speakers = useMemo(
    () =>
      Array.from(
        new Set(segments.map((s) => s.speaker_label).filter(Boolean)),
      ).sort(),
    [segments],
  );

  /** Display name of the speaker the chat is scoped to (null = meeting-wide). */
  const selectedSpeakerName = selectedSpeaker
    ? (segments.find((s) => s.speaker_label === selectedSpeaker)
        ?.speaker_name ?? selectedSpeaker)
    : null;

  useEffect(() => {
    if (!id) return;
    refresh();
  }, [id]);

  // While the meeting is still advancing through a pipeline stage, poll
  // so the page auto-refreshes the stage tracker and transitions to the
  // transcript/summary once processing finishes. This also covers the
  // post-READY hooks (summary, action items, Jira, indexing, email),
  // which run with the meeting already READY — those surface their own
  // ``processing_stage``. A FAILED meeting keeps its final stage for
  // display but is no longer advancing, so it is excluded.
  const isProcessing =
    meeting?.status === 'UPLOADED' ||
    meeting?.status === 'PROCESSING' ||
    (meeting?.status === 'READY' && !!meeting?.processing_stage);
  useEffect(() => {
    if (!id || !isProcessing) return;
    const t = setInterval(() => refresh({ poll: true }), 5000);
    return () => clearInterval(t);
  }, [id, isProcessing]);

  // Once the meeting is READY, fetch the summary + action items
  // automatically so the tabs are populated without a manual click.
  // The backend generates both in the background right after the
  // transcript is ready.
  const isReady = meeting?.status === 'READY';
  useEffect(() => {
    if (!id || !isReady) return;
    loadSummary();
    loadActions();
  }, [id, isReady]);

  // The backend may still be generating the summary (a single Ollama
  // call can take a few minutes). While it is missing, keep polling
  // (bounded) so the Summary / Action Items tabs fill in automatically
  // once generation finishes.
  const summaryMissing = isReady && summaryStatus === 'not_found';
  useEffect(() => {
    if (!id || !summaryMissing) return;
    let polls = 0;
    const MAX_POLLS = 150; // ~20 minutes at 8s (outlasts the backend's
    // auto-finalize cooldown + a long single Ollama generation)
    const t = setInterval(() => {
      polls += 1;
      if (polls > MAX_POLLS) {
        clearInterval(t);
        return;
      }
      loadSummary(true);
      loadActions(true);
    }, 8000);
    return () => clearInterval(t);
  }, [id, summaryMissing]);

  // Sequence + overlap guards: switching between meetings quickly must not
  // let an older meeting's response overwrite the newer one, and the 5s
  // processing poll must not stack requests on a slow network.
  const refreshSeq = useRef(0);
  const refreshInFlight = useRef(false);

  async function refresh(opts: { poll?: boolean } = {}) {
    if (!id) return;
    if (opts.poll && refreshInFlight.current) return; // skip overlapped poll tick
    const seq = ++refreshSeq.current;
    refreshInFlight.current = true;
    try {
      const m = await meetingsApi.get(id);
      if (seq !== refreshSeq.current) return;
      setMeeting(m);
      if (m.status === 'READY') {
        const [t, p] = await Promise.all([
          meetingsApi.transcript(id),
          participantsApi.list(id),
        ]);
        if (seq !== refreshSeq.current) return;
        setSegments(t);
        setParticipants(p);
      } else {
        if (seq !== refreshSeq.current) return;
        setSegments([]);
        setParticipants([]);
      }
    } catch (e: any) {
      if (seq !== refreshSeq.current) return;
      setError(e.message ?? 'Failed to load');
    } finally {
      if (seq === refreshSeq.current) refreshInFlight.current = false;
    }
  }

  async function loadSummary(force = false) {
    if (!id) return;
    if (summary && !force) return;
    setSummaryError(undefined);
    try {
      const s = await summaryApi.get(id);
      setSummary(s);
      setSummaryStatus('ok');
    } catch (e: any) {
      // Map the error code from the apiClient interceptor to a status
      // string the panel can render.
      const code = (e as any)?.code;
      const status: 'not_found' | 'not_ready' | 'unavailable' | 'error' =
        code === 'SUMMARY_NOT_FOUND'
          ? 'not_found'
          : code === 'MEETING_NOT_READY'
            ? 'not_ready'
            : code === 'OLLAMA_UNAVAILABLE'
              ? 'unavailable'
              : 'error';
      setSummary(null);
      setSummaryStatus(status);
      setSummaryError(e?.message);
    }
  }

  async function loadActions(force = false) {
    if (!id) return;
    // Note: an empty list ([]) is a valid, cached result — but a
    // "not generated yet" state looks identical. Allow refetching an
    // empty list so items that were extracted in the background after
    // the first load still appear.
    if (actions !== null && !force) return;
    setActionsError(undefined);
    try {
      const resp: ActionItemListResponse = await actionItemsApi.list(id);
      setActions(resp.items);
      setActionsStatus('ok');
    } catch (e: any) {
      const code = (e as any)?.code;
      const status: 'not_ready' | 'unavailable' | 'error' =
        code === 'MEETING_NOT_READY'
          ? 'not_ready'
          : code === 'OLLAMA_UNAVAILABLE'
            ? 'unavailable'
            : 'error';
      setActions(null);
      setActionsStatus(status);
      setActionsError(e?.message);
    }
  }

  async function loadTab(t: Tab) {
    if (!id) return;
    // Ignore tab-switch spam while the previous tab's data is loading.
    if (tabLoadInFlight.current) return;
    tabLoadInFlight.current = true;
    setTab(t);
    try {
      if (t === 'summary') await loadSummary();
      if (t === 'actions') await loadActions();
      if (t === 'jira' && jiraLinks === null) await loadJiraLinks();
      if (t === 'jobs' && jobs.length === 0) setJobs(await jobsApi.list(id));
    } finally {
      tabLoadInFlight.current = false;
    }
  }

  async function loadJiraLinks() {
    if (!id) return;
    try {
      const resp: JiraLinkListResponse = await jiraApi.listLinks(id);
      setJiraLinks(resp.items);
      setJiraLinksError(null);
    } catch (e: any) {
      setJiraLinksError(e?.message ?? 'Failed to load Jira links');
    }
  }

  async function sendEmail() {
    if (!id) return;
    // Duplicate-send protection: sending twice could email every
    // participant twice, so block re-entrant clicks for the in-flight
    // request and surface errors instead of failing silently.
    await emailAction.run(async () => {
      try {
        const resp = await emailApi.send(id, {});
        setEmailResult(resp);
        setEmailError(null);
      } catch (e: any) {
        setEmailError(e?.message ?? 'Failed to send email');
      }
    });
  }

  async function ask() {
    const q = question.trim();
    if (!id || !q) return;
    if (chatLoading) return; // one AI request at a time
    setChatLoading(true);
    setChatError(null);
    setChatResult(null);
    setCopied(false);
    try {
      const resp = await chatApi.ask({
        question: q,
        meeting_id: id,
        speaker_label: selectedSpeaker ?? undefined,
      });
      setChatResult(resp);
    } catch (e: any) {
      const code = e?.code;
      const status = e?.status;
      if (status === 400 || code === 'EMPTY_QUESTION') {
        setChatError('Please enter a non-empty question.');
      } else if (status === 404) {
        setChatError('Meeting not found.');
      } else if (status === 503 || code === 'OLLAMA_UNAVAILABLE') {
        setChatError(
          'The AI assistant is not reachable right now. Please try again later.',
        );
      } else if (
        ['ERR_NETWORK', 'ECONNABORTED', 'ECONNREFUSED', 'ETIMEDOUT'].includes(code)
      ) {
        setChatError(
          'Unable to reach the server. Please check your connection and try again.',
        );
      } else {
        setChatError(e?.message ?? 'Something went wrong. Please try again.');
      }
    } finally {
      setChatLoading(false);
    }
  }

  async function copyAnswer() {
    if (!chatResult) return;
    try {
      await navigator.clipboard.writeText(chatResult.answer);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      /* clipboard unavailable */
    }
  }

  if (error) return <div className="error-banner">{error}</div>;
  if (!meeting) return <p className="muted">Loading…</p>;

  const transcriptQueryTrimmed = transcriptQuery.trim().toLowerCase();
  const transcriptMatchCount = transcriptQueryTrimmed
    ? segments.filter((s) => s.text.toLowerCase().includes(transcriptQueryTrimmed)).length
    : 0;

  function formatDuration(seconds: number | null): string {
    if (seconds == null) return '—';
    const s = Math.round(seconds);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${s % 60}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
  }

  return (
    <div className="fade-in-up">
      {/* Meeting hero */}
      <div className="meeting-hero">
        <div className="meeting-hero__status">{meeting.status}</div>
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            gap: 16,
            alignItems: 'flex-start',
            flexWrap: 'wrap',
            position: 'relative',
            zIndex: 1,
          }}
        >
          <h2 className="meeting-hero__title" style={{ margin: 0 }}>
            {meeting.title}
          </h2>
          <Link to={`/meetings/${id}/edit-speakers`} className="btn btn--secondary">
            Edit Speakers
          </Link>
        </div>
        <div className="meeting-hero__meta" style={{ marginTop: 14 }}>
          <span className="meeting-hero__meta-item">
            Source: {meeting.source}
          </span>
          <span className="meeting-hero__meta-item">
            Language: {meeting.language ?? '—'}
          </span>
          <span className="meeting-hero__meta-item">
            Duration: {formatDuration(meeting.duration_seconds)}
          </span>
          <span className="meeting-hero__meta-item">
            Created: {new Date(meeting.created_at).toLocaleDateString(undefined, {
              month: 'short',
              day: 'numeric',
              year: 'numeric',
            })}
          </span>
          {meeting.external_meeting_id && (
            <span className="meeting-hero__meta-item">
              Platform meeting: {meeting.external_meeting_id}
              {(() => {
                const joinUrl = platformJoinUrl(meeting);
                return joinUrl ? (
                  <a
                    href={joinUrl}
                    target="_blank"
                    rel="noreferrer"
                    style={{ color: '#fff', textDecoration: 'underline', marginLeft: 6 }}
                  >
                    Join ↗
                  </a>
                ) : null;
              })()}
            </span>
          )}
        </div>
      </div>

      {meeting.status === 'READY' && summary?.executive_summary && (
        <div className="summary-card">
          <div className="summary-card__top">
            <div>
              <div className="summary-card__title">{meeting.title}</div>
              <div className="summary-card__meta">
                <span className="summary-card__meta-item">
                  {ICONS.calendar}
                  {new Date(meeting.created_at).toLocaleDateString(undefined, {
                    month: 'short',
                    day: 'numeric',
                    year: 'numeric',
                  })}
                </span>
                <span className="summary-card__meta-item">
                  {ICONS.clock}
                  {formatDuration(meeting.duration_seconds)}
                </span>
                <span className="summary-card__meta-item">
                  {ICONS.users}
                  {participants.length} attendee
                  {participants.length === 1 ? '' : 's'}
                </span>
              </div>
            </div>
            {participants.length > 0 && (
              <div className="summary-card__attendees">
                {participants.slice(0, 6).map((p) => (
                  <span
                    key={p.id}
                    className="summary-card__avatar"
                    title={p.name}
                  >
                    {attendeeInitials(p.name)}
                  </span>
                ))}
                {participants.length > 6 && (
                  <span className="muted" style={{ fontSize: 12 }}>
                    +{participants.length - 6}
                  </span>
                )}
              </div>
            )}
          </div>
          <div className="summary-card__exec">
            <span className="summary-card__exec-label">
              ✨ Executive summary
            </span>
            {summary.executive_summary}
          </div>
        </div>
      )}

      <div className="card">
        <AudioPlayer src={meetingsApi.audioUrl(id!)} />
        <ProcessingTracker
          stage={meeting.processing_stage ?? null}
          status={meeting.status}
          error={meeting.error_message}
        />
        {meeting.error_message && (
          <div className="error-banner">{meeting.error_message}</div>
        )}
      </div>

      <div className="card">
        <div className="tabs">
          <button className={tab === 'transcript' ? 'active' : ''} onClick={() => setTab('transcript')}>
            Transcript
          </button>
          <button className={tab === 'summary' ? 'active' : ''} onClick={() => loadTab('summary')}>
            Summary
          </button>
          <button className={tab === 'actions' ? 'active' : ''} onClick={() => loadTab('actions')}>
            Action Items
          </button>
          <button className={tab === 'jira' ? 'active' : ''} onClick={() => loadTab('jira')}>
            Jira
          </button>
          <button className={tab === 'email' ? 'active' : ''} onClick={() => setTab('email')}>
            Email
          </button>
          <button className={tab === 'chat' ? 'active' : ''} onClick={() => setTab('chat')}>
            AI Chat
          </button>
          <button className={tab === 'jobs' ? 'active' : ''} onClick={() => loadTab('jobs')}>
            Jobs
          </button>
        </div>

        {tab === 'transcript' && (
          <>
            {meeting.status !== 'READY' ? (
              <p className="muted">
                Transcript will appear once processing completes.
                {isProcessing && ' Auto-refreshing…'}
              </p>
            ) : (
              <>
                <div className="transcript-search">
                  <input
                    className="input"
                    value={transcriptQuery}
                    onChange={(e) => setTranscriptQuery(e.target.value)}
                    placeholder="Search the transcript…"
                    aria-label="Search transcript"
                  />
                  {transcriptQueryTrimmed && (
                    <span className="transcript-search__count">
                      {transcriptMatchCount} match
                      {transcriptMatchCount === 1 ? '' : 'es'}
                    </span>
                  )}
                </div>
                <TranscriptList
                  segments={segments}
                  highlight={transcriptQuery}
                  speakerCount={speakerCount ?? undefined}
                  onSpeakerChat={(label) => {
                    setSelectedSpeaker(label);
                    setTab('chat');
                    setChatResult(null);
                    setChatError(null);
                  }}
                />
              </>
            )}
          </>
        )}

        {tab === 'summary' && (
          <SummaryPanel
            meetingId={id!}
            initial={summary}
            loadStatus={summaryStatus}
            loadError={summaryError}
            onRefresh={() => loadSummary(true)}
          />
        )}

        {tab === 'actions' && (
          <ActionItemsPanel
            meetingId={id!}
            initial={actions}
            loadStatus={actionsStatus}
            loadError={actionsError}
            onRefresh={() => loadActions(true)}
          />
        )}

        {tab === 'jira' && (
          <div>
            <h3>Jira Links</h3>
            <p className="muted">
              Each pushed action item creates a Jira issue; the URL is
              stored on the row below. Use the "Push to Jira" button on
              the Action Items tab to push new items.
            </p>
            {jiraLinksError && (
              <div className="error-banner">{jiraLinksError}</div>
            )}
            {jiraLinks === null && !jiraLinksError ? (
              <p className="muted">Loading…</p>
            ) : jiraLinks && jiraLinks.length > 0 ? (
              <table className="data">
                <thead>
                  <tr>
                    <th>Jira Key</th>
                    <th>Action Item</th>
                    <th>Created</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {jiraLinks.map((link) => (
                    <tr key={link.id}>
                      <td>
                        {link.jira_key ? (
                          <a
                            href={link.jira_url}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            {link.jira_key}
                          </a>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td>
                        <code>{link.action_item_id.slice(0, 8)}</code>
                      </td>
                      <td>
                        {new Date(link.created_at).toLocaleString()}
                      </td>
                      <td>
                        {link.error_message ? (
                          <span style={{ color: 'var(--danger-text)' }}>
                            Failed
                          </span>
                        ) : (
                          <span style={{ color: 'var(--success-text)' }}>Pushed</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="muted">No Jira links yet.</p>
            )}
          </div>
        )}

        {tab === 'email' && (
          <div>
            <h3>Email Transcript</h3>
            <p className="muted">
              Sends the meeting details and transcript to all participants with email addresses
              (or to custom recipients below).
            </p>
            <button
              className="btn"
              onClick={sendEmail}
              disabled={emailAction.pending}
              aria-busy={emailAction.pending || undefined}
            >
              {emailAction.pending && (
                <span className="spinner btn-spinner" aria-hidden="true" />
              )}
              {emailAction.pending ? 'Sending…' : 'Send Email'}
            </button>
            {emailError && (
              <div className="error-banner" style={{ marginTop: '0.75rem' }} role="alert">
                {emailError}
              </div>
            )}
            {emailResult && (
              <div
                className="card"
                style={{ marginTop: '1rem', padding: 20 }}
              >
                <div
                  className="row wrap"
                  style={{ gap: 10, marginBottom: 14 }}
                >
                  <span
                    className={`summary-badge ${
                      ['sent', 'saved', 'delivered'].includes(
                        emailResult.status.toLowerCase(),
                      )
                        ? 'summary-badge--green'
                        : emailResult.status.toLowerCase() === 'failed'
                          ? 'summary-badge--red'
                          : 'summary-badge--amber'
                    }`}
                  >
                    Status: {emailResult.status}
                  </span>
                  <span className="summary-badge summary-badge--blue">
                    Delivered via: {emailResult.delivered_via}
                  </span>
                  <span className="summary-badge summary-badge--gray">
                    {emailResult.recipients.length} recipient
                    {emailResult.recipients.length === 1 ? '' : 's'}
                  </span>
                </div>

                {emailResult.recipients.length > 0 ? (
                  <div className="table-container">
                    <table className="data">
                      <thead>
                        <tr>
                          <th style={{ width: 56 }}>#</th>
                          <th>Recipient</th>
                        </tr>
                      </thead>
                      <tbody>
                        {emailResult.recipients.map((email, i) => (
                          <tr key={email}>
                            <td className="muted">{i + 1}</td>
                            <td>
                              <span className="ai-owner">
                                <span
                                  className="ai-owner__avatar"
                                  style={{
                                    background:
                                      'linear-gradient(135deg, #2563eb, #7c3aed)',
                                  }}
                                >
                                  {email.slice(0, 2).toUpperCase()}
                                </span>
                                <span
                                  className="ai-owner__name"
                                  style={{ fontFamily: 'var(--font-mono)', fontSize: 13 }}
                                >
                                  {email}
                                </span>
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="muted">No recipients.</p>
                )}

                {emailResult.path && (
                  <p className="muted" style={{ marginTop: 14 }}>
                    <strong>Path:</strong> <code>{emailResult.path}</code>
                  </p>
                )}
                {emailResult.message && (
                  <p className="muted" style={{ marginTop: 6 }}>
                    {emailResult.message}
                  </p>
                )}
              </div>
            )}
          </div>
        )}

        {tab === 'chat' && (
          <div>
            <h3>AI Chat</h3>
            <p className="muted">
              Ask a question about this meeting. The answer is grounded in
              the meeting's transcript + summary.
            </p>
            {speakers.length > 0 && (
              <div
                className="row"
                style={{ marginTop: '0.5rem', gap: '0.5rem', alignItems: 'center' }}
              >
                <label htmlFor="chat-speaker" style={{ marginRight: '0.5rem' }}>
                  Scope to speaker:
                </label>
                <select
                  id="chat-speaker"
                  className="input"
                  value={selectedSpeaker ?? ''}
                  onChange={(e) => setSelectedSpeaker(e.target.value || null)}
                  disabled={chatLoading}
                >
                  <option value="">Entire Meeting</option>
                  {speakers.map((s) => (
                    <option key={s} value={s}>
                      {segments.find((seg) => seg.speaker_label === s)
                        ?.speaker_name ?? s}
                    </option>
                  ))}
                </select>
                {selectedSpeakerName && (
                  <span className="muted" style={{ marginLeft: '0.5rem' }}>
                    Chatting about: {selectedSpeakerName}
                  </span>
                )}
              </div>
            )}
            <div className="row panel-actions" style={{ marginTop: '1rem' }}>
              <input
                className="input flex-1"
                value={question}
                onChange={(e) => {
                  setQuestion(e.target.value);
                  if (chatError) setChatError(null);
                }}
                placeholder={
                  selectedSpeaker
                    ? `Ask about ${selectedSpeakerName ?? selectedSpeaker}…`
                    : `Ask about this meeting…`
                }
                onKeyDown={(e) => e.key === 'Enter' && !chatLoading && ask()}
                disabled={chatLoading}
              />
              <button
                className="btn"
                onClick={ask}
                disabled={!question.trim() || chatLoading}
                aria-busy={chatLoading || undefined}
              >
                {chatLoading && (
                  <span className="spinner btn-spinner" aria-hidden="true" />
                )}
                {chatLoading ? 'Thinking…' : 'Ask'}
              </button>
            </div>
            {chatLoading && (
              <div className="chat-typing" style={{ marginTop: '1rem' }}>
                <span />
                <span />
                <span />
              </div>
            )}
            {chatError && (
              <div className="error-banner" style={{ marginTop: '1rem' }}>
                {chatError}
              </div>
            )}
            {chatResult && (
              <div className="card" style={{ marginTop: '1rem' }}>
                <div className="row" style={{ justifyContent: 'space-between', alignItems: 'center' }}>
                  <h4 style={{ margin: 0 }}>Answer</h4>
                  <div className="chat-message__actions" style={{ marginLeft: 0 }}>
                    <button
                      className="chat-message__action-btn"
                      onClick={copyAnswer}
                      aria-label="Copy answer"
                      title="Copy answer"
                    >
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <rect x="9" y="9" width="13" height="13" rx="2" />
                        <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
                      </svg>
                    </button>
                    {copied && <span style={{ fontSize: 11, color: 'var(--success)' }}>Copied!</span>}
                  </div>
                </div>
                <Markdown>{chatResult.answer}</Markdown>
                <CitationList citations={chatResult.citations} />
              </div>
            )}
          </div>
        )}

        {tab === 'jobs' && (
          <div>
            <h3>Job History</h3>
            {jobs.length === 0 ? (
              <p className="muted">No jobs recorded.</p>
            ) : (
              <table className="data">
                <thead>
                  <tr>
                    <th>Type</th>
                    <th>Status</th>
                    <th>Started</th>
                    <th>Finished</th>
                    <th>Error</th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.map((j) => (
                    <tr key={j.id}>
                      <td>{j.job_type}</td>
                      <td>{j.status}</td>
                      <td className="muted">{j.started_at ? new Date(j.started_at).toLocaleString() : '—'}</td>
                      <td className="muted">{j.finished_at ? new Date(j.finished_at).toLocaleString() : '—'}</td>
                      <td className="muted">{j.error_message ?? ''}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}
      </div>

      <div className="card">
        <h3>Participants</h3>
        <ParticipantList
          meetingId={id!}
          participants={participants}
          onChange={async () => {
            setParticipants(await participantsApi.list(id!));
          }}
        />
      </div>

      <div className="card">
        <h3>Per-Assignee Notifications</h3>
        <p className="muted">
          One email is sent per action item with a resolved assignee.
        </p>
        <NotificationList meetingId={id!} />
      </div>
    </div>
  );
}
