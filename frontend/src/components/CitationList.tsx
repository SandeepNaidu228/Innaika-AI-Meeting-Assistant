import { Link } from 'react-router-dom';
import type { ChatCitation } from '../types';

/** Format a seconds value as HH:MM:SS (or MM:SS under an hour). */
function formatTimecode(seconds: number | null | undefined): string {
  if (seconds == null || !isFinite(seconds)) return '';
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${String(h).padStart(2, '0')}:${mm}:${ss}` : `${mm}:${ss}`;
}

const SOURCE_LABELS: Record<string, string> = {
  TRANSCRIPT: 'Transcript',
  SUMMARY: 'Summary',
  DECISION: 'Decision',
  ACTION_ITEM: 'Action item',
};

/** Strip filler so citation quotes read cleanly. */
function cleanQuote(text: string): string {
  return (text ?? '').replace(/\s+/g, ' ').trim();
}

export function CitationList({ citations }: { citations: ChatCitation[] }) {
  if (!citations || citations.length === 0) return null;

  // Dedupe identical chunks (the same source audio uploaded as
  // multiple meetings produces identical chunk text).
  const seen = new Set<string>();
  const unique = citations.filter((c) => {
    const key = `${c.meeting_id ?? ''}|${c.text ?? ''}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });

  return (
    <div className="chat-citations">
      <div className="chat-citations__summary">
        Sources ({unique.length})
      </div>
      <div className="chat-citations__list">
        {unique.map((c, i) => {
          const timecode = formatTimecode(c.start_time);
          const label = SOURCE_LABELS[c.source_type ?? ''] ?? c.source_type ?? 'Source';
          const quote = cleanQuote(c.text);
          if (!quote) return null;
          return (
            <div className="chat-citation" key={`${c.meeting_id ?? ''}-${i}`}>
              <div className="chat-citation__meta">
                <span className={`citation-badge citation-badge--${(c.source_type || 'CHUNK').toLowerCase()}`}>
                  {label}
                </span>
                {c.speaker_label && (
                  <span className="chat-citation__speaker" title="Speaker">
                    {c.speaker_label}
                  </span>
                )}
                {timecode && (
                  <span className="chat-citation__time">{timecode}</span>
                )}
                {c.meeting_id ? (
                  <Link to={`/meetings/${c.meeting_id}`} className="chat-citation__source">
                    {c.meeting_title || 'Meeting'}
                  </Link>
                ) : (
                  <span className="chat-citation__source">{c.meeting_title}</span>
                )}
              </div>
              <div className="chat-citation__text">“{quote}”</div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
