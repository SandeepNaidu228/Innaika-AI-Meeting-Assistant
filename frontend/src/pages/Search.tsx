import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { searchApi } from '../api';
import type { SearchResponse } from '../types';
import { SearchBar } from '../components/SearchBar';
import { usePendingAction } from '../hooks/usePending';

/**
 * Phase 7 (FR-12): search page.
 *
 * The backend's ``/api/search`` now queries ChromaDB first and
 * falls back to PostgreSQL ``ILIKE`` on failure. The response
 * shape is ``{meetings: [{meeting, matches: [{chunk_id, text,
 * score, source_type, speaker_label, start_time, end_time,
 * meeting_id}]}], backend}``. The page renders both shapes
 * uniformly (the backend normalizes them).
 */
export function Search() {
  const [params, setParams] = useSearchParams();
  const initialQ = params.get('q') ?? '';
  const [query, setQuery] = useState(initialQ);
  const [result, setResult] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Duplicate-request guard for the search action.
  const searchAction = usePendingAction();

  useEffect(() => {
    if (initialQ) doSearch(initialQ);
  }, []);

  async function doSearch(q: string) {
    if (!q.trim()) return;
    await searchAction.run(async () => {
      setLoading(true);
      setError(null);
      setParams({ q });
      try {
        const data = await searchApi.search(q);
        setResult(data);
      } catch (e: any) {
        const status = e?.response?.status;
        const code = e?.response?.data?.error?.code;
        if (status === 400 && code === 'EMPTY_QUERY') {
          setError('Please enter a non-empty query.');
        } else {
          setError(e?.message ?? 'Search failed');
        }
      } finally {
        setLoading(false);
      }
    });
  }

  return (
    <div className="fade-in-up">
      {/* Standard page header */}
      <div className="page-header">
        <div>
          <h1 className="page-header__title">Search</h1>
          <p className="page-header__subtitle">
            Search transcripts, summaries, decisions, and action items across
            your meeting corpus. Backed by ChromaDB; the keyword fallback runs
            automatically if the vector store is unavailable.
          </p>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 20 }}>
        <SearchBar
          onSearch={(q) => {
            setQuery(q);
            doSearch(q);
          }}
          initialValue={query}
          placeholder="Search transcripts and titles…"
          pending={searchAction.pending}
        />
        <p className="muted" style={{ marginTop: 8 }}>
          Semantic vector search over every processed meeting — quotes, topics,
          decisions and action items included.
        </p>
      </div>

      {error && <div className="error-banner">{error}</div>}
      {loading && (
        <div className="card">
          <div className="skeleton skeleton--card" />
          <div className="skeleton skeleton--card" style={{ marginTop: 12 }} />
        </div>
      )}

      {result && !loading && (
        <>
          <div
            className="row"
            style={{
              gap: 10,
              marginBottom: 16,
              color: 'var(--muted)',
              fontSize: 'var(--text-sm)',
              flexWrap: 'wrap',
            }}
          >
            <span className="summary-badge summary-badge--blue">
              {result.total_meetings} meeting{result.total_meetings === 1 ? '' : 's'} match
              &quot;{result.query}&quot;
            </span>
            <span className="summary-badge summary-badge--gray">
              backend: <code>{result.backend}</code>
            </span>
          </div>

          {result.meetings.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state__title">No matches</div>
              <p className="empty-state__text">
                Nothing found for &quot;{result.query}&quot;. Try a different
                phrase or fewer keywords.
              </p>
            </div>
          ) : (
            result.meetings.map((m) => (
              <div key={m.meeting.id} className="search-result-meeting">
                <div className="search-result-meeting__header">
                  <div className="meeting-row__icon">
                    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      <path d="m22 8-6 4 6 4V8Z" />
                      <rect x="2" y="6" width="14" height="12" rx="2" />
                    </svg>
                  </div>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <Link
                      to={`/meetings/${m.meeting.id}`}
                      style={{ fontSize: 'var(--text-base)', fontWeight: 600, color: 'var(--text)' }}
                    >
                      {m.meeting.title}
                    </Link>
                    <div className="muted" style={{ marginTop: 2, fontSize: 'var(--text-xs)' }}>
                      {new Date(m.meeting.created_at).toLocaleDateString(undefined, {
                        month: 'short',
                        day: 'numeric',
                        year: 'numeric',
                      })}
                    </div>
                  </div>
                  <span className="summary-badge summary-badge--gray">
                    {m.matches.length} match{m.matches.length === 1 ? '' : 'es'}
                  </span>
                </div>
                {m.matches.length > 0 && (
                  <div className="search-result-meeting__matches">
                    {m.matches.map((match) => (
                      <div key={match.chunk_id} className="search-match">
                        <div className="search-match__meta">
                          <span className="citation-badge">
                            {match.speaker_label || match.source_type || 'CHUNK'}
                          </span>
                          {match.start_time != null && match.end_time != null && (
                            <span>
                              {formatSeconds(match.start_time)}–{formatSeconds(match.end_time)}
                            </span>
                          )}
                          <span>score {match.score.toFixed(3)}</span>
                        </div>
                        <div className="search-match__text">{match.text}</div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))
          )}
        </>
      )}
    </div>
  );
}

function formatSeconds(s: number): string {
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  const rem = s - m * 60;
  return `${m}m ${rem.toFixed(0)}s`;
}
