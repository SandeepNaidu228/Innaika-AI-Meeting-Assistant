import { useEffect, useState } from 'react';
import { actionItemsApi, jiraApi } from '../api';
import type {
  ActionItem,
  ActionItemCreatePayload,
  ActionItemStatus,
  JiraLink,
  JiraPushResponse,
} from '../types';

type LoadStatus = 'ok' | 'not_ready' | 'unavailable' | 'error';

// ---------------------------------------------------------------------------
// Small presentation helpers for the action-items table
// ---------------------------------------------------------------------------

/** Deterministic gradient per owner name so avatars stay stable. */
const OWNER_GRADIENTS = [
  'linear-gradient(135deg, #2563eb, #7c3aed)',
  'linear-gradient(135deg, #059669, #0d9488)',
  'linear-gradient(135deg, #d97706, #dc2626)',
  'linear-gradient(135deg, #7c3aed, #db2777)',
  'linear-gradient(135deg, #0891b2, #2563eb)',
  'linear-gradient(135deg, #334155, #475569)',
];

function ownerGradient(name: string): string {
  let h = 0;
  for (let i = 0; i < name.length; i++) {
    h = (h * 31 + name.charCodeAt(i)) >>> 0;
  }
  return OWNER_GRADIENTS[h % OWNER_GRADIENTS.length];
}

function ownerInitials(name: string): string {
  // Drop parenthetical hints like "I (speaker)" before computing
  // initials so the avatar reads cleanly.
  const cleaned = name.replace(/\([^)]*\)/g, ' ').trim();
  const parts = cleaned.split(/\s+/).filter(Boolean);
  if (parts.length === 0) return '?';
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

/**
 * Due-date presentation: urgency colouring + friendly labels. Returns
 * ``{ cls, label }`` where ``cls`` is one of ``'' | 'overdue' | 'soon'``
 * and ``label`` is the human-friendly text.
 */
function dueDateState(
  due: string | null,
  status: ActionItemStatus,
): { cls: string; label: string } | null {
  if (!due) return null;
  const d = new Date(due);
  if (Number.isNaN(d.getTime())) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const dueDay = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diffDays = Math.round(
    (dueDay.getTime() - today.getTime()) / 86_400_000,
  );
  const base = dueDay.toLocaleDateString(undefined, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
  // Finished items never look urgent.
  if (status === 'DONE' || status === 'CANCELLED') {
    return { cls: '', label: base };
  }
  if (diffDays < 0) return { cls: 'overdue', label: `Overdue · ${base}` };
  if (diffDays === 0) return { cls: 'soon', label: 'Today' };
  if (diffDays === 1) return { cls: 'soon', label: 'Tomorrow' };
  if (diffDays <= 3) return { cls: 'soon', label: base };
  return { cls: '', label: base };
}

/** Status pill colour per status. */
const STATUS_PILL: Record<ActionItemStatus, string> = {
  OPEN: 'pill--open',
  DONE: 'pill--done',
  CANCELLED: 'pill--cancelled',
};

interface Props {
  meetingId: string;
  /**
   * Initial items loaded by the parent. The panel re-loads when
   * ``onRefresh`` is called (e.g. after the user clicks a Refresh
   * button).
   */
  initial: ActionItem[] | null;
  loadStatus: LoadStatus;
  loadError?: string;
  onRefresh: () => void;
}

export function ActionItemsPanel({
  meetingId,
  initial,
  loadStatus,
  loadError,
  onRefresh,
}: Props) {
  const [items, setItems] = useState<ActionItem[] | null>(initial);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [task, setTask] = useState('');
  const [ownerName, setOwnerName] = useState('');
  const [dueDateRaw, setDueDateRaw] = useState('');
  // Jira push UI state.
  const [pushBanner, setPushBanner] = useState<{
    kind: 'ok' | 'error';
    message: string;
    failed: { action_item_id: string; error: string }[];
  } | null>(null);
  const [jiraLinks, setJiraLinks] = useState<JiraLink[] | null>(null);

  // Sync external ``initial`` updates (e.g. after parent refresh)
  // into local state.
  useEffect(() => {
    setItems(initial);
  }, [initial]);

  // Load existing JiraLink rows for the meeting on mount + after
  // every successful push.
  async function refreshJiraLinks() {
    try {
      const resp = await jiraApi.listLinks(meetingId);
      setJiraLinks(resp.items);
    } catch (e) {
      // 404 (meeting not found) is fine; the panel should still
      // render. Other errors are silently ignored — the push
      // endpoint will surface its own error if there's a real
      // problem.
      setJiraLinks([]);
    }
  }

  useEffect(() => {
    refreshJiraLinks();
    // We intentionally only re-fetch when the meeting id changes;
    // the function is stable for the lifetime of the component.
  }, [meetingId]);

  if (loadStatus === 'not_ready') {
    return (
      <div>
        <h3>Action Items</h3>
        <p className="muted">
          The meeting has not finished processing yet. Action items will
          be available once the transcript is ready.
        </p>
      </div>
    );
  }

  if (loadStatus === 'unavailable') {
    return (
      <div>
        <h3>Action Items</h3>
        <div className="error-banner">
          <strong>LLM service unavailable.</strong> LLM is not reachable.
          You can still add action items manually.
        </div>
      </div>
    );
  }

  if (loadStatus === 'error') {
    return (
      <div>
        <h3>Action Items</h3>
        <div className="error-banner">
          {loadError ?? 'Failed to load action items.'}
        </div>
        <button className="btn" onClick={onRefresh}>
          Retry
        </button>
      </div>
    );
  }

  async function setStatus(item: ActionItem, status: ActionItemStatus) {
    if (busyId !== null) return; // one item update at a time
    setBusyId(item.id);
    setFormError(null);
    try {
      const updated = await actionItemsApi.patch(meetingId, item.id, { status });
      setItems((cur) =>
        cur == null ? cur : cur.map((i) => (i.id === updated.id ? updated : i)),
      );
    } catch (e: any) {
      setFormError(e?.message ?? 'Failed to update status');
    } finally {
      setBusyId(null);
    }
  }

  async function submitManual(e: React.FormEvent) {
    e.preventDefault();
    if (busyId !== null) return; // guard duplicate submits while saving
    if (!task.trim()) {
      setFormError('Task is required');
      return;
    }
    setBusyId('new');
    setFormError(null);
    const payload: ActionItemCreatePayload = {
      task: task.trim(),
      owner_name: ownerName.trim() || null,
      due_date_raw: dueDateRaw.trim() || null,
    };
    try {
      const created = await actionItemsApi.create(meetingId, payload);
      setItems((cur) => (cur == null ? [created] : [...cur, created]));
      setTask('');
      setOwnerName('');
      setDueDateRaw('');
      setShowForm(false);
    } catch (e: any) {
      setFormError(e?.message ?? 'Failed to create action item');
    } finally {
      setBusyId(null);
    }
  }

  async function pushToJira() {
    if (busyId !== null) return; // guard duplicate pushes
    setBusyId('jira-push');
    setFormError(null);
    setPushBanner(null);
    try {
      // The push endpoint defaults to all OPEN items with no
      // successful JiraLink. The Phase 6 spec calls this out: the
      // ``action_item_ids`` body field is optional. We omit it here
      // to push the full set.
      const result: JiraPushResponse = await jiraApi.push(meetingId, {});
      const created = result.created.length;
      const skipped = result.skipped.length;
      const failed = result.failed.length;
      const summary =
        `Created ${created}, skipped ${skipped}, failed ${failed}`;
      if (failed > 0) {
        setPushBanner({
          kind: 'error',
          message: summary,
          failed: result.failed,
        });
      } else if (created === 0 && skipped === 0) {
        setPushBanner({
          kind: 'ok',
          message: 'No items to push.',
          failed: [],
        });
      } else {
        setPushBanner({ kind: 'ok', message: summary, failed: [] });
      }
      await refreshJiraLinks();
    } catch (e: any) {
      const code = e?.code;
      const message =
        code === 'JIRA_NOT_CONFIGURED'
          ? 'Jira is not configured. Set the JIRA_* env vars in the backend .env.'
          : e?.message ?? 'Failed to push to Jira';
      setPushBanner({ kind: 'error', message, failed: [] });
    } finally {
      setBusyId(null);
    }
  }

  const list = items ?? [];
  const sorted = [...list].sort((a, b) => {
    if (a.due_date && b.due_date) return a.due_date.localeCompare(b.due_date);
    if (a.due_date) return -1;
    if (b.due_date) return 1;
    return a.created_at.localeCompare(b.created_at);
  });
  const openCount = list.filter((i) => i.status === 'OPEN').length;
  const doneCount = list.filter((i) => i.status === 'DONE').length;

  // The checkbox only toggles between OPEN and DONE; a CANCELLED
  // item is reopened instead of silently being marked done.
  async function toggleDone(item: ActionItem) {
    const next: ActionItemStatus =
      item.status === 'OPEN' ? 'DONE' : 'OPEN';
    await setStatus(item, next);
  }

  // Map action_item_id → JiraLink for quick lookup in the table.
  const linkByItem: Record<string, JiraLink> = {};
  if (jiraLinks) {
    for (const link of jiraLinks) {
      linkByItem[link.action_item_id] = link;
    }
  }

  return (
    <div>
      <div className="row" style={{ alignItems: 'baseline', marginBottom: 8 }}>
        <h3 style={{ margin: 0 }}>Action Items</h3>
        {list.length > 0 && (
          <span className="muted" style={{ fontSize: 13 }}>
            {openCount} open · {doneCount} done
          </span>
        )}
      </div>

      {list.length === 0 ? (
        <p className="muted">No action items extracted yet.</p>
      ) : (
        <div className="table-container">
          <table className="data action-items-table">
            <thead>
              <tr>
                <th>Task</th>
                <th>Owner</th>
                <th>Due Date</th>
                <th>Status</th>
                <th>Jira</th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((item) => {
                const link = linkByItem[item.id];
                const owner = item.owner_name_raw?.trim() || null;
                const due = dueDateState(item.due_date, item.status);
                const done = item.status === 'DONE';
                return (
                  <tr key={item.id} className={done ? 'row--done' : ''}>
                    <td>
                      <div className="ai-task">
                        <button
                          type="button"
                          className={`ai-task__check${done ? ' checked' : ''}`}
                          onClick={() => toggleDone(item)}
                          disabled={busyId === item.id}
                          title={done ? 'Reopen' : 'Mark done'}
                          aria-label={done ? 'Reopen action item' : 'Mark action item done'}
                        >
                          {done && (
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                              <path d="M20 6 9 17l-5-5" />
                            </svg>
                          )}
                        </button>
                        <span className={`ai-task__text${done ? ' done' : ''}`}>
                          {item.task}
                        </span>
                      </div>
                    </td>
                    <td>
                      {owner ? (
                        <span className="ai-owner">
                          <span
                            className="ai-owner__avatar"
                            style={{ background: ownerGradient(owner) }}
                          >
                            {ownerInitials(owner)}
                          </span>
                          <span className="ai-owner__name">{owner}</span>
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      {due ? (
                        <span className={`ai-due${due.cls ? ` ai-due--${due.cls}` : ''}`}>
                          {due.cls === 'overdue' && (
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                              <circle cx="12" cy="12" r="10" />
                              <path d="M12 8v4" />
                              <path d="M12 16h.01" />
                            </svg>
                          )}
                          {due.label}
                        </span>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                    <td>
                      <select
                        className={`status-pill status-select ${STATUS_PILL[item.status]}`}
                        value={item.status}
                        onChange={(e) =>
                          setStatus(item, e.target.value as ActionItemStatus)
                        }
                        disabled={busyId === item.id}
                        aria-label="Action item status"
                      >
                        <option value="OPEN">Open</option>
                        <option value="DONE">Done</option>
                        <option value="CANCELLED">Cancelled</option>
                      </select>
                    </td>
                    <td>
                      {link ? (
                        link.error_message ? (
                          <span
                            className="ai-jira ai-jira--failed"
                            title={link.error_message}
                          >
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                              <circle cx="12" cy="12" r="10" />
                              <path d="m15 9-6 6" />
                              <path d="m9 9 6 6" />
                            </svg>
                            Failed
                          </span>
                        ) : (
                          <a
                            className="ai-jira"
                            href={link.jira_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            title={`Open ${link.jira_key} in Jira`}
                          >
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                              <path d="M7 8v8a5 5 0 0 0 10 0V6.5a3.5 3.5 0 0 0-7 0V15a2 2 0 0 0 4 0V8" />
                            </svg>
                            {link.jira_key}
                          </a>
                        )
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <div className="row panel-actions" style={{ marginTop: '1rem' }}>
        <button
          className="btn"
          onClick={() => setShowForm((v) => !v)}
          disabled={busyId !== null}
        >
          {showForm ? 'Cancel' : 'Add manually'}
        </button>
        <button className="btn secondary" onClick={onRefresh}>
          Refresh
        </button>
        <button
          className="btn"
          onClick={pushToJira}
          disabled={busyId !== null || list.length === 0}
          aria-busy={busyId === 'jira-push' || undefined}
        >
          {busyId === 'jira-push' && (
            <span className="spinner btn-spinner" aria-hidden="true" />
          )}
          {busyId === 'jira-push' ? 'Pushing…' : 'Push to Jira'}
        </button>
      </div>

      {formError && <p className="error-banner">{formError}</p>}

      {pushBanner && (
        <div
          className={pushBanner.kind === 'error' ? 'error-banner' : 'warning-banner'}
          style={{ marginTop: '0.75rem' }}
        >
          <strong>{pushBanner.message}</strong>
          {pushBanner.failed.length > 0 && (
            <ul style={{ margin: '0.25rem 0 0 1rem', padding: 0 }}>
              {pushBanner.failed.map((f) => (
                <li key={f.action_item_id} style={{ fontSize: 12 }}>
                  <code>{f.action_item_id.slice(0, 8)}</code>: {f.error}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {showForm && (
        <form onSubmit={submitManual} className="col" style={{ marginTop: '1rem' }}>
          <input
            className="input"
            value={task}
            onChange={(e) => setTask(e.target.value)}
            placeholder="Task description"
            required
          />
          <input
            className="input"
            value={ownerName}
            onChange={(e) => setOwnerName(e.target.value)}
            placeholder="Owner name (optional, e.g. Alice)"
          />
          <input
            className="input"
            value={dueDateRaw}
            onChange={(e) => setDueDateRaw(e.target.value)}
            placeholder="Due date (e.g. next Friday, 2026-08-15)"
          />
          <div className="row">
            <button
              type="submit"
              className="btn"
              disabled={busyId === 'new'}
              aria-busy={busyId === 'new' || undefined}
            >
              {busyId === 'new' && (
                <span className="spinner btn-spinner" aria-hidden="true" />
              )}
              {busyId === 'new' ? 'Saving…' : 'Save'}
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
