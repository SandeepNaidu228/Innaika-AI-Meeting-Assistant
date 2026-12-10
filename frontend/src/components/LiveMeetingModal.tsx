import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { liveMeetingsApi } from '../api/liveMeetings';
import { integrationsApi, type IntegrationPlatform } from '../api/integrations';
import type { LiveMeeting } from '../types';
import { PLATFORM_LABELS, PlatformIcon } from './PlatformIcon';

function formatDuration(secs: number | null | undefined): string {
  if (secs == null) return '—';
  const s = Math.max(0, Math.round(secs));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(sec).padStart(2, '0');
  return h > 0 ? `${h}h ${mm}m ${ss}s` : `${m}m ${ss}s`;
}

function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  return new Date(iso).toLocaleString();
}

function isLocked(live: LiveMeeting) {
  return live.status === 'UPLOADED';
}

const FETCH_PLACEHOLDER: Record<string, string> = {
  zoom: 'Zoom meeting id (e.g. 829 9403 1257)',
  teams: 'Teams meeting id or join link',
  google_meet: 'Google Meet code (e.g. abc-defg-hij)',
};

const FETCH_HINTS: Record<string, string> = {
  zoom: 'Enter the real Zoom meeting id (or paste the Zoom meeting link) and fetch — the topic, host, start time and participant details (names, ids, join links, emails when the account allows sharing) are pulled from Zoom automatically.',
  teams: 'Enter the Teams meeting id (or paste the meeting join link) and fetch — the subject, organizer, start time and attendees are pulled from Microsoft Graph automatically.',
  google_meet: 'Enter the Google Meet code (e.g. abc-defg-hij) and fetch — the start time and participant details are pulled from the Google Meet API. (Meet does not expose a topic or host, so those stay as entered.)',
};

export function LiveMeetingModal({
  live,
  onClose,
  onUpdated,
  onUploaded,
}: {
  live: LiveMeeting;
  onClose: () => void;
  onUpdated: (live: LiveMeeting) => void;
  onUploaded: (meetingId: string) => void;
}) {
  const [displayName, setDisplayName] = useState('');
  const [participantId, setParticipantId] = useState('');
  const [participantLink, setParticipantLink] = useState('');
  const [email, setEmail] = useState('');
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [progress, setProgress] = useState<number | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [integrationConfigured, setIntegrationConfigured] = useState<
    boolean | null
  >(null);
  const [meetingIdInput, setMeetingIdInput] = useState(live.meeting_number);
  const [fetching, setFetching] = useState(false);

  useEffect(() => {
    setMeetingIdInput(live.meeting_number);
  }, [live.meeting_number]);

  useEffect(() => {
    let mounted = true;
    integrationsApi
      .status(live.platform as IntegrationPlatform)
      .then((s) => mounted && setIntegrationConfigured(s.configured))
      .catch(() => mounted && setIntegrationConfigured(false));
    return () => {
      mounted = false;
    };
  }, [live.platform]);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') onClose();
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  async function refresh() {
    const fresh = await liveMeetingsApi.get(live.id);
    onUpdated(fresh);
  }

  async function addParticipant(e: React.FormEvent) {
    e.preventDefault();
    if (busy || fetching) return; // one modal action at a time
    if (!displayName.trim()) {
      setFormError('Display name is required');
      return;
    }
    setFormError(null);
    setBusy(true);
    try {
      await liveMeetingsApi.addParticipant(live.id, {
        display_name: displayName.trim(),
        participant_id: participantId.trim() || null,
        participant_link: participantLink.trim() || null,
        email: email.trim() || null,
      });
      setDisplayName('');
      setParticipantId('');
      setParticipantLink('');
      setEmail('');
      await refresh();
    } catch (err: any) {
      setFormError(err.message ?? 'Failed to add participant');
    } finally {
      setBusy(false);
    }
  }

  async function removeParticipant(pid: string) {
    if (busy) return;
    setBusy(true);
    setRemovingId(pid);
    try {
      await liveMeetingsApi.removeParticipant(live.id, pid);
      await refresh();
    } catch (err: any) {
      setFormError(err.message ?? 'Failed to remove participant');
    } finally {
      setBusy(false);
      setRemovingId(null);
    }
  }

  async function fetchFromPlatform() {
    if (fetching || busy) return;
    setFetching(true);
    setFormError(null);
    try {
      const updated = await liveMeetingsApi.fetchParticipants(
        live.id,
        meetingIdInput.trim() || undefined,
      );
      onUpdated(updated);
    } catch (err: any) {
      setFormError(
        err.message ?? `Failed to fetch from ${PLATFORM_LABELS[live.platform] ?? live.platform}`,
      );
    } finally {
      setFetching(false);
    }
  }

  async function endMeeting() {
    if (busy || fetching) return;
    setBusy(true);
    setFormError(null);
    try {
      const ended = await liveMeetingsApi.end(live.id);
      onUpdated(ended);
    } catch (err: any) {
      setFormError(err.message ?? 'Failed to end meeting');
    } finally {
      setBusy(false);
    }
  }

  async function discardMeeting() {
    if (busy || fetching) return;
    setBusy(true);
    try {
      await liveMeetingsApi.discard(live.id);
      onClose();
    } catch (err: any) {
      setFormError(err.message ?? 'Failed to discard meeting');
    } finally {
      setBusy(false);
    }
  }

  async function uploadVideo() {
    if (busy || !file) return;
    setBusy(true);
    setUploadError(null);
    setProgress(0);
    try {
      const result = await liveMeetingsApi.upload(live.id, file, (e) => {
        if (e.total) setProgress(Math.round((e.loaded / e.total) * 100));
      });
      onUploaded(result.meeting_id);
    } catch (err: any) {
      setUploadError(err.message ?? 'Upload failed');
    } finally {
      setBusy(false);
      setProgress(null);
    }
  }

  const locked = isLocked(live);

  return (
    <div className="modal-overlay" onClick={onClose} role="dialog" aria-modal="true" aria-label={`Meeting ${live.meeting_number}`}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal__header">
          <div className="modal__title">
            <span className="modal__platform-icon">
              <PlatformIcon platform={live.platform} size={20} />
            </span>
            <div>
              <div className="modal__platform">
                {PLATFORM_LABELS[live.platform] ?? live.platform}
              </div>
              <div className="modal__meeting-number">{live.meeting_number}</div>
            </div>
          </div>
          <div className="modal__header-actions">
            {live.status === 'ACTIVE' && (
              <span className="live-indicator" role="status" aria-live="polite">
                <span className="live-indicator__dot" aria-hidden="true" />
                Live
                {live.duration_seconds != null && (
                  <>
                    {' · '}
                    <span className="mono">{formatDuration(live.duration_seconds)}</span>
                  </>
                )}
              </span>
            )}
            <span className={`status-pill ${live.status}`}>{live.status}</span>
            <button className="modal__close" onClick={onClose} aria-label="Close">
              ✕
            </button>
          </div>
        </div>

        <div className="modal__body">
          <div className="live-details-grid">
            <div className="live-detail">
              <div className="live-detail__label">Topic / Title</div>
              <div className="live-detail__value">{live.topic}</div>
            </div>
            <div className="live-detail">
              <div className="live-detail__label">Host</div>
              <div className="live-detail__value">{live.host_name}</div>
            </div>
            <div className="live-detail">
              <div className="live-detail__label">Started</div>
              <div className="live-detail__value">{fmtTime(live.started_at)}</div>
            </div>
            <div className="live-detail">
              <div className="live-detail__label">Ended</div>
              <div className="live-detail__value">{fmtTime(live.ended_at)}</div>
            </div>
            <div className="live-detail">
              <div className="live-detail__label">Duration</div>
              <div className="live-detail__value">
                {formatDuration(live.duration_seconds)}
              </div>
            </div>
          </div>

          <div className="modal__section">
            <div className="modal__section-title">
              Participants ({live.participants.length})
            </div>
            {integrationConfigured === false && (
              <p className="muted" style={{ marginTop: 4 }}>
                {PLATFORM_LABELS[live.platform] ?? live.platform} integration is
                not configured — add participants manually. Configure the{' '}
                {PLATFORM_LABELS[live.platform] ?? live.platform} API in
                Settings to auto-fetch them.
              </p>
            )}
            {integrationConfigured && !locked && (
              <div className="fetch-row">
                <input
                  className="input"
                  value={meetingIdInput}
                  onChange={(e) => setMeetingIdInput(e.target.value)}
                  placeholder={FETCH_PLACEHOLDER[live.platform]}
                  aria-label="Platform meeting id"
                />
                <button
                  className="btn"
                  onClick={fetchFromPlatform}
                  disabled={fetching || busy || !meetingIdInput.trim()}
                >
                  <PlatformIcon platform={live.platform} size={14} />
                  {fetching
                    ? 'Fetching…'
                    : `Fetch from ${PLATFORM_LABELS[live.platform] ?? live.platform}`}
                </button>
              </div>
            )}
            {integrationConfigured && !locked && (
              <p className="muted" style={{ marginTop: 6 }}>
                {FETCH_HINTS[live.platform]}
              </p>
            )}
            {live.participants.length === 0 ? (
              <p className="muted">No participants added yet.</p>
            ) : (
              <div className="table-container" style={{ marginTop: 8 }}>
                <table className="data">
                  <thead>
                    <tr>
                      <th>Display name</th>
                      <th>Participant id</th>
                      <th>Live link</th>
                      <th>Email</th>
                      {!locked && <th />}
                    </tr>
                  </thead>
                  <tbody>
                    {live.participants.map((p) => (
                      <tr key={p.id}>
                        <td>{p.display_name}</td>
                        <td className="muted">{p.participant_id ?? '—'}</td>
                        <td className="muted">
                          {p.participant_link ? (
                            <a
                              href={p.participant_link}
                              target="_blank"
                              rel="noreferrer"
                            >
                              Join link
                            </a>
                          ) : (
                            '—'
                          )}
                        </td>
                        <td className="muted">{p.email ?? '—'}</td>
                        {!locked && (
                          <td>
                            <button
                              className="btn btn--danger btn--sm"
                              onClick={() => removeParticipant(p.id)}
                              disabled={busy}
                              aria-busy={removingId === p.id || undefined}
                            >
                              {removingId === p.id && (
                                <span className="spinner btn-spinner" aria-hidden="true" />
                              )}
                              {removingId === p.id ? 'Removing…' : 'Remove'}
                            </button>
                          </td>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {!locked && (
              <form className="participant-form" onSubmit={addParticipant}>
                <input
                  className="input"
                  placeholder="Display name *"
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  required
                />
                <input
                  className="input"
                  placeholder="Participant id"
                  value={participantId}
                  onChange={(e) => setParticipantId(e.target.value)}
                />
                <input
                  className="input"
                  placeholder="Live participant link"
                  value={participantLink}
                  onChange={(e) => setParticipantLink(e.target.value)}
                />
                <input
                  className="input"
                  type="email"
                  placeholder="Email (if available)"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                />
                <button
                  className="btn"
                  type="submit"
                  disabled={busy}
                  aria-busy={busy || undefined}
                >
                  {busy ? 'Adding…' : 'Add'}
                </button>
              </form>
            )}
          </div>

          {!locked && (
            <div className="modal__section modal__section--actions">
              <button
                className="btn"
                onClick={endMeeting}
                disabled={busy || live.status === 'ENDED'}
                aria-busy={busy && live.status !== 'ENDED' || undefined}
                title="End the meeting — the real details and participant report are collected from the platform automatically"
              >
                {busy && live.status !== 'ENDED' && (
                  <span className="spinner btn-spinner" aria-hidden="true" />
                )}
                {live.status === 'ENDED'
                  ? 'Meeting ended'
                  : busy
                    ? 'Ending…'
                    : 'End meeting'}
              </button>
              <button
                className="btn secondary"
                onClick={discardMeeting}
                disabled={busy}
                aria-busy={busy || undefined}
              >
                {busy ? 'Discarding…' : 'Discard'}
              </button>
              {live.status === 'ACTIVE' && (
                <p className="muted" style={{ flexBasis: '100%', marginTop: 4 }}>
                  Ending the meeting pulls the real participants and details
                  from {PLATFORM_LABELS[live.platform] ?? live.platform}{' '}
                  automatically.
                </p>
              )}
            </div>
          )}
        </div>

        <div className="modal__footer">
          <div className="modal__section-title">Upload meeting recorded video</div>
          {locked ? (
            <p className="muted">
              Recording uploaded —{' '}
              {live.meeting_id ? (
                <Link to={`/meetings/${live.meeting_id}`}>open meeting</Link>
              ) : (
                'processing'
              )}
            </p>
          ) : (
            <>
              <div className="upload-row">
                <input
                  className="input"
                  type="file"
                  accept=".mp3,.wav,.mp4,.webm,.m4a,.m4v,.mov,.mkv,.aac,.ogg,.opus,.flac"
                  onChange={(e) => setFile(e.target.files?.[0] ?? null)}
                />
                <button
                  className="btn"
                  onClick={uploadVideo}
                  disabled={busy || !file}
                  aria-busy={busy || undefined}
                >
                  {busy && <span className="spinner btn-spinner" aria-hidden="true" />}
                  {busy ? 'Uploading…' : 'Upload video'}
                </button>
              </div>
              {file && (
                <p className="muted" style={{ marginTop: 6 }}>
                  {file.name} — once processed, detected speakers are mapped to
                  the participant names above.
                </p>
              )}
              {progress != null && (
                <div className="progress-bar" role="progressbar" aria-valuenow={progress}>
                  <div className="progress-bar__fill" style={{ width: `${progress}%` }} />
                </div>
              )}
            </>
          )}
          {formError && <div className="error-banner">{formError}</div>}
          {uploadError && <div className="error-banner">{uploadError}</div>}
        </div>
      </div>
    </div>
  );
}
