import React from 'react';

/**
 * Lightweight Markdown renderer for LLM chat answers.
 *
 * Renders the small, predictable Markdown subset the RAG system prompt
 * tells the model to produce: ``##``/``###`` headings, ``-`` bullets,
 * numbered lists, ``**bold**``, ``*italic*``, `` `code` ``, links, and
 * paragraphs. Deliberately NOT a full Markdown engine — the model's
 * output format is constrained by the backend prompt, so a tiny
 * parser keeps the bundle small and the rendering predictable.
 *
 * The output is escaped by default; ``<a>`` links are the only raw
 * HTML rendered, and only for http(s) URLs.
 */

/** Inline formatting: **bold**, *italic*, `code`, [link](url). */
function renderInline(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  // Split on inline markers, keeping the delimiters so we can match.
  const parts = text.split(/(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`|\[[^\]]+\]\([^)]+\))/g);

  parts.forEach((part, i) => {
    if (!part) return;
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      nodes.push(<strong key={i}>{part.slice(2, -2)}</strong>);
    } else if (part.startsWith('*') && part.endsWith('*') && part.length > 2) {
      nodes.push(<em key={i}>{part.slice(1, -1)}</em>);
    } else if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      nodes.push(<code key={i}>{part.slice(1, -1)}</code>);
    } else {
      const linkMatch = part.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
      if (linkMatch) {
        const url = linkMatch[2];
        if (/^https?:\/\//i.test(url)) {
          nodes.push(
            <a key={i} href={url} target="_blank" rel="noopener noreferrer">
              {linkMatch[1]}
            </a>,
          );
        } else {
          nodes.push(linkMatch[1]);
        }
      } else {
        nodes.push(part);
      }
    }
  });
  return nodes;
}

function renderLine(line: string, key: number): React.ReactNode {
  // Headings
  const heading = line.match(/^(#{2,4})\s+(.+)$/);
  if (heading) {
    const level = Math.min(heading[1].length, 4) as 2 | 3 | 4;
    const Tag = `h${level}` as 'h2' | 'h3' | 'h4';
    return <Tag key={key}>{renderInline(heading[2])}</Tag>;
  }
  // Blockquote
  if (line.startsWith('> ')) {
    return <blockquote key={key}>{renderInline(line.slice(2))}</blockquote>;
  }
  // Plain paragraph
  return <p key={key}>{renderInline(line)}</p>;
}

export function Markdown({ children }: { children: string }) {
  const text = String(children ?? '').replace(/\r\n/g, '\n');
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  let listType: 'ul' | 'ol' | null = null;
  let items: string[] = [];
  let key = 0;

  const flushList = () => {
    if (!listType) return;
    const Tag = listType;
    blocks.push(
      <Tag key={`list-${key++}`}>
        {items.map((item, i) => (
          <li key={i}>{renderInline(item)}</li>
        ))}
      </Tag>,
    );
    items = [];
    listType = null;
  };

  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    const bullet = line.match(/^\s*[-*]\s+(.+)$/);
    const numbered = line.match(/^\s*\d+[.)]\s+(.+)$/);

    if (bullet) {
      if (listType !== 'ul') {
        flushList();
        listType = 'ul';
      }
      items.push(bullet[1]);
      continue;
    }
    if (numbered) {
      if (listType !== 'ol') {
        flushList();
        listType = 'ol';
      }
      items.push(numbered[1]);
      continue;
    }
    flushList();
    if (line.trim() === '') continue;
    blocks.push(renderLine(line, key++));
  }
  flushList();

  return <div className="markdown-body">{blocks}</div>;
}
