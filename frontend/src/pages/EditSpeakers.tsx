import { useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import {
  meetingsApi,
  participantsApi,
  speakersApi,
} from '../api';
import type {
  Meeting,
  Participant,
  SpeakerListEntry,
  SpeakerMapping,
} from '../types';
import { SpeakerMappingTable } from '../components/SpeakerMappingTable';

export function EditSpeakers() {
  const { id } = useParams<{ id: string }>();
  const [meeting, setMeeting] = useState<Meeting | null>(null);
  const [participants, setParticipants] = useState<Participant[]>([]);
  const [speakers, setSpeakers] = useState<SpeakerListEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!id) return;
    refresh();
  }, [id]);

  async function refresh() {
    if (!id) return;
    try {
      const [m, p, s] = await Promise.all([
        meetingsApi.get(id),
        participantsApi.list(id),
        speakersApi.list(id),
      ]);
      setMeeting(m);
      setParticipants(p);
      setSpeakers(s.items);
    } catch (e: any) {
      setError(e.message ?? 'Failed to load');
    }
  }

  /**
   * Persist the speaker → name/role mappings.
   *
   * ``customNames`` holds free-text entries typed by the user (e.g.
   * SPEAKER_00 → "Team Lead"). Each name is resolved to a meeting
   * participant first — reusing an existing same-named participant
   * (case-insensitive) or creating a new one via the participants API —
   * and then mapped with the regular bulk endpoint, which stamps the
   * resolved name onto every matching transcript segment.
   */
  async function applyMapping(
    mapping: Record<string, string | null>,
    customNames: Record<string, string> = {},
  ) {
    if (!id) return;
    setBusy(true);
    try {
      const fullMapping: Record<string, string | null> = { ...mapping };
      const byName = new Map<string, Participant>();
      for (const [label, rawName] of Object.entries(customNames)) {
        const name = rawName.trim();
        if (!name) continue;
        const key = name.toLowerCase();
        let participant = byName.get(key);
        if (!participant) {
          // Reuse an existing meeting participant with the same name
          // instead of creating a duplicate for every save.
          const found = participants.find(
            (p) => p.name.trim().toLowerCase() === key,
          );
          if (found) {
            participant = found;
          } else {
            participant = await participantsApi.create(id, { name });
          }
          byName.set(key, participant);
          if (!found) {
            setParticipants((prev) => [...prev, participant as Participant]);
          }
        }
        fullMapping[label] = participant.id;
      }
      const result: SpeakerMapping[] = await speakersApi.mapBulk(id, fullMapping);
      await refresh();
      return result;
    } finally {
      setBusy(false);
    }
  }

  if (error) return <div className="error-banner">{error}</div>;
  if (!meeting) return <p className="muted">Loading…</p>;

  return (
    <div className="fade-in-up">
      <div className="page-header">
        <div>
          <h1 className="page-header__title">Edit Speakers</h1>
          <p className="page-header__subtitle">{meeting.title}</p>
        </div>
        <div className="page-header__actions">
          <Link to={`/meetings/${id}`} className="btn btn--secondary">
            ← Back to meeting
          </Link>
        </div>
      </div>

      <div className="card">
        {speakers.length === 0 ? (
          <p className="muted">
            No speakers yet. Process the meeting to detect speakers.
          </p>
        ) : (
          <SpeakerMappingTable
            speakers={speakers}
            onChange={applyMapping}
            disabled={busy}
          />
        )}
      </div>
    </div>
  );
}
