import { useEffect, useState } from 'react';
import { notificationsApi } from '../api';
import type { Notification, NotificationStatus } from '../types';

interface Props {
  meetingId: string;
}

const STATUS_LABEL: Record<NotificationStatus, string> = {
  QUEUED: 'Queued',
  SENT: 'Sent',
  FAILED: 'Failed',
  SKIPPED: 'Skipped',
};

export function NotificationList({ meetingId }: Props) {
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoading(true);
      setError(null);
      try {
        const data = await notificationsApi.list({ meeting_id: meetingId });
        if (cancelled) return;
        setNotifications(data.items);
        setTotal(data.total);
      } catch (e: any) {
        if (cancelled) return;
        setError(e.message ?? 'Failed to load notifications');
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [meetingId]);

  if (loading) {
    return <p className="muted">Loading notifications…</p>;
  }
  if (error) {
    return <div className="error-banner">{error}</div>;
  }
  if (total === 0) {
    return (
      <p className="muted">
        No per-assignee notifications yet. They will appear here once
        action items are extracted and dispatched.
      </p>
    );
  }

  return (
    <table className="data">
      <thead>
        <tr>
          <th>Recipient</th>
          <th>Subject</th>
          <th>Status</th>
          <th>Sent</th>
        </tr>
      </thead>
      <tbody>
        {notifications.map((n) => (
          <tr key={n.id}>
            <td>{n.recipient_email || '—'}</td>
            <td>{n.subject}</td>
            <td>
              <span className={`status-pill ${n.status === 'SENT' ? 'READY' : n.status === 'FAILED' ? 'FAILED' : 'UPLOADED'}`}>
                {STATUS_LABEL[n.status]}
              </span>
            </td>
            <td className="muted">
              {n.sent_at ? new Date(n.sent_at).toLocaleString() : '—'}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
