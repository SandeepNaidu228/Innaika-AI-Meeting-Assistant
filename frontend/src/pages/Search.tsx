
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  ArrowUpRight,
  Clock3,
  FileText,
  Search as SearchIcon,
  Sparkles,
} from "lucide-react";

import { searchApi } from "../api";
import type { SearchResponse } from "../types";
import { SearchBar } from "../components/SearchBar";
import { usePendingAction } from "../hooks/usePending";

export function Search() {
  const [params, setParams] = useSearchParams();
  const initialQuery = params.get("q") ?? "";

  const [query, setQuery] = useState(initialQuery);
  const [result, setResult] = useState<SearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const searchAction = usePendingAction();

  useEffect(() => {
    if (initialQuery) {
      void doSearch(initialQuery);
    }
  }, []);

  async function doSearch(value: string) {
    const trimmed = value.trim();
    if (!trimmed) return;

    await searchAction.run(async () => {
      setLoading(true);
      setError(null);
      setParams({ q: trimmed });

      try {
        const response = await searchApi.search(trimmed);
        setResult(response);
      } catch (e: any) {
        const status = e?.response?.status;
        const code = e?.response?.data?.error?.code;

        if (status === 400 && code === "EMPTY_QUERY") {
          setError("Please enter a search query.");
        } else {
          setError(e?.message ?? "Search failed. Please try again.");
        }
      } finally {
        setLoading(false);
      }
    });
  }

  return (
    <div className="innaika-search-page">
      <header className="innaika-page-intro">
        <div>
          <div className="innaika-eyebrow">
            <span className="innaika-eyebrow__dot" />
            YOUR KNOWLEDGE BASE
          </div>

          <h1 className="innaika-page-title">Find the conversation.</h1>

          <p className="innaika-page-description">
            Search across meeting transcripts and discover the exact moments
            where topics, decisions and ideas were discussed.
          </p>
        </div>
      </header>

      <section className="innaika-search-hero">
        <div className="innaika-search-hero__icon">
          <Sparkles size={19} />
        </div>

        <h2>What are you looking for?</h2>

        <p>
          Search by topic, phrase, decision, person or action item.
        </p>

        <div className="innaika-search-hero__input">
          <SearchBar
            onSearch={(value) => {
              setQuery(value);
              void doSearch(value);
            }}
            initialValue={query}
            placeholder="e.g. What did we decide about the launch?"
            pending={searchAction.pending}
          />
        </div>

        <div className="innaika-search-hero__hint">
          <SearchIcon size={13} />
          Semantic search across your processed meetings
        </div>
      </section>

      {error && (
        <div className="innaika-inline-error" role="alert">
          {error}
        </div>
      )}

      {loading && (
        <div className="innaika-search-loading">
          <div className="innaika-search-skeleton" />
          <div className="innaika-search-skeleton" />
          <div className="innaika-search-skeleton" />
        </div>
      )}

      {result && !loading && (
        <section className="innaika-search-results">
          <div className="innaika-search-results__heading">
            <div>
              <span className="innaika-eyebrow">SEARCH RESULTS</span>
              <h2>
                {result.total_meetings}{" "}
                {result.total_meetings === 1 ? "meeting" : "meetings"} found
              </h2>
              <p>
                Results for <strong>"{result.query}"</strong>
              </p>
            </div>

            <span className="innaika-search-backend">
              {result.backend}
            </span>
          </div>

          {result.meetings.length === 0 ? (
            <div className="innaika-search-empty">
              <div className="innaika-search-empty__icon">
                <SearchIcon size={22} />
              </div>
              <h3>No matching conversations</h3>
              <p>
                Try different keywords or a broader phrase. You can search
                for topics, people, decisions and commitments.
              </p>
            </div>
          ) : (
            <div className="innaika-search-result-list">
              {result.meetings.map((item) => (
                <article
                  key={item.meeting.id}
                  className="innaika-search-result"
                >
                  <div className="innaika-search-result__header">
                    <div className="innaika-search-result__file-icon">
                      <FileText size={18} />
                    </div>

                    <div className="innaika-search-result__meeting">
                      <Link to={`/meetings/${item.meeting.id}`}>
                        {item.meeting.title}
                        <ArrowUpRight size={14} />
                      </Link>

                      <span>
                        <Clock3 size={12} />
                        {new Date(item.meeting.created_at).toLocaleDateString(
                          undefined,
                          {
                            month: "short",
                            day: "numeric",
                            year: "numeric",
                          },
                        )}
                      </span>
                    </div>

                    <span className="innaika-match-count">
                      {item.matches.length}{" "}
                      {item.matches.length === 1 ? "match" : "matches"}
                    </span>
                  </div>

                  {item.matches.length > 0 && (
                    <div className="innaika-search-matches">
                      {item.matches.map((match) => (
                        <div
                          key={match.chunk_id}
                          className="innaika-search-match"
                        >
                          <div className="innaika-search-match__meta">
                            <span className="innaika-search-match__speaker">
                              {match.speaker_label ||
                                match.source_type ||
                                "Transcript"}
                            </span>

                            {match.start_time != null &&
                              match.end_time != null && (
                                <span className="innaika-search-match__time">
                                  {formatSeconds(match.start_time)} –{" "}
                                  {formatSeconds(match.end_time)}
                                </span>
                              )}
                          </div>

                          <p>{match.text}</p>
                        </div>
                      ))}
                    </div>
                  )}
                </article>
              ))}
            </div>
          )}
        </section>
      )}

      {!result && !loading && (
        <div className="innaika-search-empty-hint">
          <span>Search your meeting history</span>
          <span>Summaries · Transcripts · Decisions · Action items</span>
        </div>
      )}
    </div>
  );
}

function formatSeconds(seconds: number): string {
  if (seconds < 60) return `${seconds.toFixed(1)}s`;

  const minutes = Math.floor(seconds / 60);
  const remaining = seconds - minutes * 60;

  return `${minutes}m ${remaining.toFixed(0)}s`;
}
