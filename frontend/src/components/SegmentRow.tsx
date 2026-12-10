import type { Segment } from '../types';

interface Props {
  segment: Segment;
  /** Case-insensitive keyword to highlight inside the text (optional). */
  highlight?: string;
}

function fmt(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

function highlightText(text: string, keyword: string): React.ReactNode {
  const q = keyword.trim();
  if (!q) return text;
  const idx = text.toLowerCase().indexOf(q.toLowerCase());
  if (idx === -1) return text;
  return (
    <>
      {text.slice(0, idx)}
      <mark className="hl">{text.slice(idx, idx + q.length)}</mark>
      {text.slice(idx + q.length)}
    </>
  );
}

export function SegmentRow({ segment, highlight }: Props) {
  const isMatch =
    !!highlight &&
    segment.text.toLowerCase().includes(highlight.trim().toLowerCase());
  return (
    <div
      className={`segment${isMatch ? ' is-match' : ''}`}
      data-segment-id={segment.id}
    >
      <span className="segment__time" title={`${fmt(segment.start_time)} – ${fmt(segment.end_time)}`}>
        {fmt(segment.start_time)}
      </span>
      <span className="segment__text">{highlightText(segment.text, highlight ?? '')}</span>
    </div>
  );
}
