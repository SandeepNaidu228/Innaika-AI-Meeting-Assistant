import { Fragment } from 'react';
import type { Segment } from '../types';
import { SegmentRow } from './SegmentRow';

interface Props {
  segments: Segment[];
  /** Optional keyword to highlight in matching rows. */
  highlight?: string;
  /** Total distinct speakers detected in the meeting (Teams-style header). */
  speakerCount?: number;
  /** Called with a speaker_label when the user clicks a speaker's Chat button. */
  onSpeakerChat?: (speakerLabel: string) => void;
}

function displayName(segment: Segment): string {
  return segment.speaker_name ?? segment.speaker_label;
}

function fmt(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

/** Short avatar label: first 2 chars of the name/label, uppercased. */
function initials(name: string): string {
  const cleaned = name.replace(/^(SPEAKER_)/, 'S');
  return cleaned.slice(0, 2).toUpperCase();
}

/**
 * Deterministic gradient per speaker label so each speaker keeps the same
 * avatar color for the whole transcript (and across re-renders).
 */
const GRADIENTS = [
  'linear-gradient(135deg, #2563eb, #7c3aed)',
  'linear-gradient(135deg, #059669, #0d9488)',
  'linear-gradient(135deg, #d97706, #dc2626)',
  'linear-gradient(135deg, #7c3aed, #db2777)',
  'linear-gradient(135deg, #0891b2, #2563eb)',
  'linear-gradient(135deg, #334155, #475569)',
  'linear-gradient(135deg, #b45309, #b91c1c)',
  'linear-gradient(135deg, #4d7c0f, #15803d)',
];

function gradientFor(label: string): string {
  let h = 0;
  for (let i = 0; i < label.length; i++) {
    h = (h * 31 + label.charCodeAt(i)) >>> 0;
  }
  return GRADIENTS[h % GRADIENTS.length];
}

interface Block {
  label: string;
  name: string;
  start: number;
  end: number;
  segments: Segment[];
}

/** Group consecutive segments from the same speaker into blocks. */
function groupBySpeaker(segments: Segment[]): Block[] {
  const blocks: Block[] = [];
  for (const s of segments) {
    const last = blocks[blocks.length - 1];
    if (last && last.label === s.speaker_label) {
      last.segments.push(s);
      last.end = s.end_time;
    } else {
      blocks.push({
        label: s.speaker_label,
        name: displayName(s),
        start: s.start_time,
        end: s.end_time,
        segments: [s],
      });
    }
  }
  return blocks;
}

export function TranscriptList({ segments, highlight, speakerCount, onSpeakerChat }: Props) {
  if (segments.length === 0) {
    return <p className="muted">No segments.</p>;
  }
  const blocks = groupBySpeaker(segments);
  return (
    <div className="transcript">
      {typeof speakerCount === 'number' && speakerCount > 0 && (
        <div className="transcript__header">
          <span className="transcript__header-badge">{speakerCount}</span>
          speaker{speakerCount === 1 ? '' : 's'} detected in this meeting
        </div>
      )}
      {blocks.map((block, i) => {
        return (
          <Fragment key={block.label + '-' + block.start}>
            {i === 0 && <div className="t-divider" aria-hidden="true" />}
            <div className="t-block">
              <div className="t-block__header">
                <span
                  className="t-block__avatar"
                  style={{ background: gradientFor(block.label) }}
                  aria-hidden="true"
                >
                  {initials(block.name)}
                </span>
                <div className="t-block__who">
                  <span className="t-block__name">{block.name}</span>
                  <span className="t-block__time">
                    {fmt(block.start)} – {fmt(block.end)}
                    {block.segments.length > 1 && (
                      <span className="t-block__count"> · {block.segments.length} segments</span>
                    )}
                  </span>
                </div>
                {onSpeakerChat && (
                  <button
                    className="btn btn--sm btn--ghost t-block__chat"
                    onClick={() => onSpeakerChat(block.label)}
                    type="button"
                    title={'Ask AI about ' + block.name}
                  >
                    Ask AI
                  </button>
                )}
              </div>
              <div className="t-block__body">
                {block.segments.map((s) => (
                  <SegmentRow key={s.id} segment={s} highlight={highlight} />
                ))}
              </div>
            </div>
            {(i < blocks.length - 1) && <div className="t-divider" aria-hidden="true" />}
          </Fragment>
        );
      })}
    </div>
  );
}
