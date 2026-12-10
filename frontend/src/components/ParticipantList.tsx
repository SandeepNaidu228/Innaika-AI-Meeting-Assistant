import { useState } from 'react';
import type { Participant, ParticipantRole } from '../types';
import { participantsApi } from '../api';
import { usePendingAction, usePendingMap } from '../hooks/usePending';

interface Props {
  meetingId: string;
  participants: Participant[];
  onChange: () => void | Promise<void>;
}

export function ParticipantList({ meetingId, participants, onChange }: Props) {
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [link, setLink] = useState('');
  const [role, setRole] = useState<ParticipantRole>('ATTENDEE');
  const [error, setError] = useState<string | null>(null);
  // Independent pending states: adding a participant and removing one never
  // block each other, and neither can fire twice while its request runs.
  const addAction = usePendingAction();
  const removeMap = usePendingMap();

  async function add(e: React.FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    setError(null);
    await addAction.run(async () => {
      try {
        await participantsApi.create(meetingId, {
          name: name.trim(),
          email: email.trim() || undefined,
          role,
          participant_link: link.trim() || undefined,
        });
        setName('');
        setEmail('');
        setLink('');
        await onChange();
      } catch (e: any) {
        setError(e.message ?? 'Failed to add participant');
      }
    });
  }

  async function remove(id: string) {
    setError(null);
    await removeMap.run(id, async () => {
      try {
        await participantsApi.remove(meetingId, id);
        await onChange();
      } catch (e: any) {
        setError(e.message ?? 'Failed to remove');
      }
    });
  }

  return (
    <div>
      {error && <div className="error-banner">{error}</div>}
      <form onSubmit={add} className="row" style={{ marginBottom: '1rem' }}>
        <input
          className="input"
          placeholder="Name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          required
        />
        <input
          className="input"
          placeholder="Email (optional)"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />
        <input
          className="input"
          placeholder="Join link (optional)"
          value={link}
          onChange={(e) => setLink(e.target.value)}
        />
        <select
          className="input"
          value={role}
          onChange={(e) => setRole(e.target.value as ParticipantRole)}
        >
          <option value="ATTENDEE">Attendee</option>
          <option value="ORGANIZER">Organizer</option>
          <option value="MANAGER">Manager</option>
          <option value="PROJECT_LEAD">Project Lead</option>
        </select>
        <button
          className="btn"
          type="submit"
          disabled={addAction.pending || !name.trim()}
          aria-busy={addAction.pending || undefined}
        >
          {addAction.pending && (
            <span className="spinner btn-spinner" aria-hidden="true" />
          )}
          {addAction.pending ? 'Adding…' : 'Add'}
        </button>
      </form>
      {participants.length === 0 ? (
        <p className="muted">No participants yet.</p>
      ) : (
        <table className="data">
          <thead>
            <tr>
              <th>Name</th>
              <th>Email</th>
              <th>Join link</th>
              <th>Role</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {participants.map((p) => (
              <tr key={p.id}>
                <td>{p.name}</td>
                <td>{p.email ?? '—'}</td>
                <td>
                  {p.participant_link ? (
                    <a
                      href={p.participant_link}
                      target="_blank"
                      rel="noreferrer"
                    >
                      Join link
                    </a>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </td>
                <td>{p.role}</td>
                <td>
                  <button
                    className="btn danger"
                    onClick={() => remove(p.id)}
                    disabled={removeMap.isPending(p.id)}
                    aria-busy={removeMap.isPending(p.id) || undefined}
                  >
                    {removeMap.isPending(p.id) && (
                      <span className="spinner btn-spinner" aria-hidden="true" />
                    )}
                    {removeMap.isPending(p.id) ? 'Removing…' : 'Remove'}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
