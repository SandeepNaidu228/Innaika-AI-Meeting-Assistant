import { useState } from 'react';
import type { SpeakerListEntry, SpeakerMapping } from '../types';

/** Fixed role choices offered in the Role column. */
const ROLE_OPTIONS = [
  'Team Lead',
  'Developer',
  'Manager',
  'Client',
  'Product Manager',
  'Project Manager',
  'QA Engineer',
  'Designer',
  'Business Analyst',
  'Stakeholder',
] as const;

/** Sentinel select value that switches to the free-text custom role box. */
const OTHER_ROLE = '__other__';

interface Draft {
  name: string;
  role: string;
  customRole: string;
  touched: boolean;
}

interface Props {
  speakers: SpeakerListEntry[];
  onChange: (
    mapping: Record<string, string | null>,
    customNames: Record<string, string>,
  ) => Promise<SpeakerMapping[] | void>;
  disabled?: boolean;
}

function draftFor(speaker: SpeakerListEntry): Draft {
  const pn = speaker.participant_name?.trim() ?? '';
  let name = '';
  let role = '';
  let customRole = '';
  if (pn) {
    const m = /^(.*) \(([^()]*)\)$/.exec(pn);
    if (m) {
      name = m[1];
      const r = m[2].trim();
      if ((ROLE_OPTIONS as readonly string[]).includes(r)) {
        role = r;
      } else {
        role = OTHER_ROLE;
        customRole = r;
      }
    } else if ((ROLE_OPTIONS as readonly string[]).includes(pn)) {
      role = pn;
    } else {
      name = pn;
    }
  }
  return { name, role, customRole, touched: false };
}

function draftsFor(speakers: SpeakerListEntry[]): Record<string, Draft> {
  const drafts: Record<string, Draft> = {};
  speakers.forEach((s) => {
    drafts[s.speaker_label] = draftFor(s);
  });
  return drafts;
}

export function SpeakerMappingTable({ speakers, onChange, disabled }: Props) {
  const [drafts, setDrafts] = useState<Record<string, Draft>>(() => draftsFor(speakers));
  const [savedRows, setSavedRows] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [savingLabels, setSavingLabels] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);

  function draftForLabel(label: string): Draft {
    const existing = speakers.find((s) => s.speaker_label === label);
    return drafts[label] ?? (existing ? draftFor(existing) : { name: '', role: '', customRole: '', touched: false });
  }

  function patchDraft(label: string, patch: Partial<Draft>) {
    setDrafts((prev) => ({
      ...prev,
      [label]: { ...draftForLabel(label), ...patch, touched: true },
    }));
    setSavedRows((prev) => ({ ...prev, [label]: false }));
  }

  /** Compose the stored display string: "Name", "Role" or "Name (Role)". */
  function composedDisplay(draft: Draft): string {
    const name = draft.name.trim();
    const role = draft.role === OTHER_ROLE ? draft.customRole.trim() : draft.role;
    if (name && role) return name + ' (' + role + ')';
    if (name) return name;
    return role;
  }

  function collectToSave(labels: string[]) {
    const wanted = new Set(labels);
    const mapping: Record<string, string | null> = {};
    const customNames: Record<string, string> = {};
    for (const s of speakers) {
      if (!wanted.has(s.speaker_label)) continue;
      const draft = draftForLabel(s.speaker_label);
      if (!draft.touched) continue;
      const display = composedDisplay(draft);
      if (display) {
        customNames[s.speaker_label] = display;
      } else {
        mapping[s.speaker_label] = null;
      }
    }
    return { mapping, customNames };
  }

  async function persist(labels: string[]) {
    if (busy) return; // duplicate-save guard
    setBusy(true);
    setSavingLabels((prev) => {
      const next = { ...prev };
      labels.forEach((l) => { next[l] = true; });
      return next;
    });
    setError(null);
    try {
      const { mapping, customNames } = collectToSave(labels);
      await onChange(mapping, customNames);
      setSavedRows((prev) => {
        const next = { ...prev };
        labels.forEach((l) => { next[l] = true; });
        return next;
      });
    } catch (e: any) {
      setError(e.message ?? 'Failed to save');
    } finally {
      setBusy(false);
      setSavingLabels((prev) => {
        const next = { ...prev };
        labels.forEach((l) => { delete next[l]; });
        return next;
      });
    }
  }

  async function save() {
    await persist(speakers.map((s) => s.speaker_label));
  }

  async function saveRow(label: string) {
    await persist([label]);
  }

  const touchedCount = speakers.filter(
    (s) => draftForLabel(s.speaker_label).touched && !savedRows[s.speaker_label],
  ).length;

  return (
    <div className="speaker-mapping">
      {error && <div className="error-banner">{error}</div>}

      <div className="speaker-mapping__grid">
        {speakers.map((s, idx) => {
          const draft = draftForLabel(s.speaker_label);
          const roleDatalistId = 'speaker-roles-' + s.speaker_label;
          const saved = !!savedRows[s.speaker_label];
          const saving = !!savingLabels[s.speaker_label];
          const display = composedDisplay(draft);
          return (
            <div key={s.speaker_label} className={'speaker-card' + (saved ? ' speaker-card--saved' : '')}>
              <div className="speaker-card__header">
                <div className="speaker-card__chip" aria-hidden="true">
                  {String(idx + 1).padStart(2, '0')}
                </div>
                <div className="speaker-card__title">
                  <span className="speaker-card__label">{s.speaker_label}</span>
                  <span className="speaker-card__name">
                    {display || <span className="muted">Unnamed speaker</span>}
                  </span>
                </div>
                <div className="speaker-card__meta">
                  {saved && (
                    <span className="speaker-card__saved" role="status">
                      ✓ Saved
                    </span>
                  )}
                  <span className="speaker-card__segments" title={s.segment_count + ' transcript segments'}>
                    {s.segment_count} segments
                  </span>
                </div>
              </div>

              <div className="speaker-card__fields">
                <label className="speaker-card__field">
                  <span className="speaker-card__field-label">Display name</span>
                  <input
                    className="input"
                    value={draft.name}
                    placeholder="e.g. Priya Sharma"
                    onChange={(e) => patchDraft(s.speaker_label, { name: e.target.value })}
                    disabled={disabled || busy}
                  />
                </label>
                <label className="speaker-card__field">
                  <span className="speaker-card__field-label">Role</span>
                  <select
                    className="input"
                    value={draft.role}
                    onChange={(e) => patchDraft(s.speaker_label, { role: e.target.value })}
                    disabled={disabled || busy}
                  >
                    <option value="">(no role)</option>
                    {ROLE_OPTIONS.map((r) => (
                      <option key={r} value={r}>{r}</option>
                    ))}
                    <option value={OTHER_ROLE}>Other… (write my own)</option>
                  </select>
                </label>
              </div>

              {draft.role === OTHER_ROLE && (
                <label className="speaker-card__field">
                  <span className="speaker-card__field-label">Custom role</span>
                  <input
                    className="input"
                    list={roleDatalistId}
                    value={draft.customRole}
                    placeholder="Write your own role…"
                    onChange={(e) => patchDraft(s.speaker_label, { customRole: e.target.value })}
                    disabled={disabled || busy}
                  />
                  <datalist id={roleDatalistId}>
                    <option value="Architect" />
                    <option value="Tech Lead" />
                    <option value="Scrum Master" />
                    <option value="Support Engineer" />
                    <option value="Data Scientist" />
                    <option value="Intern" />
                  </datalist>
                </label>
              )}

              <div className="speaker-card__footer">
                <button
                  className="btn btn--sm"
                  type="button"
                  onClick={() => saveRow(s.speaker_label)}
                  disabled={busy || disabled || !draft.touched}
                  aria-busy={saving || undefined}
                >
                  {saving && <span className="spinner btn-spinner" aria-hidden="true" />}
                  {saving ? 'Saving…' : saved ? 'Save changes' : 'Save speaker'}
                </button>
                {saved && (
                  <span className="speaker-card__saved-note">Applied to transcript &amp; AI chat</span>
                )}
              </div>
            </div>
          );
        })}
      </div>

      <div className="speaker-mapping__footer">
        <span className="muted">
          {touchedCount > 0
            ? touchedCount + ' speaker' + (touchedCount === 1 ? '' : 's') + ' with unsaved changes'
            : 'No unsaved changes'}
        </span>
        <button
          className="btn btn--lg"
          onClick={save}
          disabled={busy || disabled}
          aria-busy={busy || undefined}
        >
          {busy && <span className="spinner btn-spinner" aria-hidden="true" />}
          {busy ? 'Saving…' : 'Save Mappings'}
        </button>
      </div>
    </div>
  );
}
