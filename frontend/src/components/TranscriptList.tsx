
import { Fragment } from "react";
import { MessageCircle, Users } from "lucide-react";
import type { Segment } from "../types";
import { SegmentRow } from "./SegmentRow";

interface Props {
  segments: Segment[];
  highlight?: string;
  speakerCount?: number;
  onSpeakerChat?: (speakerLabel: string) => void;
}

function displayName(segment: Segment): string {
  return segment.speaker_name ?? segment.speaker_label;
}

function fmt(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function initials(name: string): string {
  const cleaned = name.replace(/^(SPEAKER_)/, "S");
  return cleaned.slice(0, 2).toUpperCase();
}

const GRADIENTS = [
  "linear-gradient(135deg, #64748b, #334155)",
  "linear-gradient(135deg, #0f766e, #164e63)",
  "linear-gradient(135deg, #a16207, #78350f)",
  "linear-gradient(135deg, #6d28d9, #4338ca)",
  "linear-gradient(135deg, #0369a1, #1e40af)",
  "linear-gradient(135deg, #475569, #1e293b)",
  "linear-gradient(135deg, #9f1239, #881337)",
  "linear-gradient(135deg, #3f6212, #166534)",
];

function gradientFor(label: string): string {
  let hash = 0;

  for (let i = 0; i < label.length; i++) {
    hash = (hash * 31 + label.charCodeAt(i)) >>> 0;
  }

  return GRADIENTS[hash % GRADIENTS.length];
}

interface Block {
  label: string;
  name: string;
  start: number;
  end: number;
  segments: Segment[];
}

function groupBySpeaker(segments: Segment[]): Block[] {
  const blocks: Block[] = [];

  for (const segment of segments) {
    const last = blocks[blocks.length - 1];

    if (last && last.label === segment.speaker_label) {
      last.segments.push(segment);
      last.end = segment.end_time;
    } else {
      blocks.push({
        label: segment.speaker_label,
        name: displayName(segment),
        start: segment.start_time,
        end: segment.end_time,
        segments: [segment],
      });
    }
  }

  return blocks;
}

export function TranscriptList({
  segments,
  highlight,
  speakerCount,
  onSpeakerChat,
}: Props) {
  if (segments.length === 0) {
    return (
      <div className="innaika-transcript-empty">
        <MessageCircle size={22} />
        <strong>No transcript available</strong>
        <span>Transcript segments will appear here once processing is complete.</span>
      </div>
    );
  }

  const blocks = groupBySpeaker(segments);

  return (
    <div className="innaika-transcript">
      {typeof speakerCount === "number" && speakerCount > 0 && (
        <div className="innaika-transcript__meta">
          <span className="innaika-transcript__meta-icon">
            <Users size={15} />
          </span>
          <span>
            <strong>{speakerCount}</strong>{" "}
            {speakerCount === 1 ? "speaker" : "speakers"} detected
          </span>
        </div>
      )}

      <div className="innaika-transcript__timeline">
        {blocks.map((block, index) => (
          <Fragment key={`${block.label}-${block.start}`}>
            <article className="innaika-speaker-block">
              <div className="innaika-speaker-block__rail">
                <span
                  className="innaika-speaker-block__avatar"
                  style={{ background: gradientFor(block.label) }}
                  aria-hidden="true"
                >
                  {initials(block.name)}
                </span>
                {index !== blocks.length - 1 && (
                  <span className="innaika-speaker-block__line" />
                )}
              </div>

              <div className="innaika-speaker-block__content">
                <header className="innaika-speaker-block__header">
                  <div className="innaika-speaker-block__identity">
                    <strong>{block.name}</strong>
                    <span>
                      {fmt(block.start)} – {fmt(block.end)}
                      {block.segments.length > 1 && (
                        <> · {block.segments.length} segments</>
                      )}
                    </span>
                  </div>

                  {onSpeakerChat && (
                    <button
                      className="innaika-speaker-block__ask"
                      onClick={() => onSpeakerChat(block.label)}
                      type="button"
                      title={`Ask AI about ${block.name}`}
                    >
                      <MessageCircle size={14} />
                      Ask AI
                    </button>
                  )}
                </header>

                <div className="innaika-speaker-block__body">
                  {block.segments.map((segment) => (
                    <SegmentRow
                      key={segment.id}
                      segment={segment}
                      highlight={highlight}
                    />
                  ))}
                </div>
              </div>
            </article>
          </Fragment>
        ))}
      </div>
    </div>
  );
}
