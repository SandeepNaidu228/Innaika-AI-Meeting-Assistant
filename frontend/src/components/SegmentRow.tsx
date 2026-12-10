
import type { Segment } from "../types";

interface Props {
  segment: Segment;
  highlight?: string;
}

function fmt(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function highlightText(text: string, keyword: string): React.ReactNode {
  const query = keyword.trim();

  if (!query) return text;

  const index = text.toLowerCase().indexOf(query.toLowerCase());

  if (index === -1) return text;

  return (
    <>
      {text.slice(0, index)}
      <mark className="innaika-transcript-highlight">
        {text.slice(index, index + query.length)}
      </mark>
      {text.slice(index + query.length)}
    </>
  );
}

export function SegmentRow({ segment, highlight }: Props) {
  const isMatch =
    !!highlight &&
    segment.text.toLowerCase().includes(highlight.trim().toLowerCase());

  return (
    <div
      className={`innaika-segment${isMatch ? " innaika-segment--match" : ""}`}
      data-segment-id={segment.id}
    >
      <time
        className="innaika-segment__time"
        title={`${fmt(segment.start_time)} – ${fmt(segment.end_time)}`}
      >
        {fmt(segment.start_time)}
      </time>

      <p className="innaika-segment__text">
        {highlightText(segment.text, highlight ?? "")}
      </p>
    </div>
  );
}
