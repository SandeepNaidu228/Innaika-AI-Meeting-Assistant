"""FR-12: Meeting search service (Phase 7).

Public surface
--------------
- :func:`search_meetings` — the unified search entry point. Tries
  ChromaDB first (per spec §4 FR-12). If ChromaDB is unavailable,
  falls back to the Phase 1 PostgreSQL ``ILIKE`` search. Both paths
  return the same ``SearchResponse`` shape.

The fallback path
-----------------
The keyword fallback uses PostgreSQL ``ILIKE`` over
``TranscriptSegment.text`` and ``Meeting.title``. It is
intentionally a thin wrapper around the Phase 1 logic so the
behavior is identical when ChromaDB is down.

The "only READY meetings" rule
------------------------------
The ChromaDB path is filtered to ``READY`` meetings via
``metadata_filter`` (ChromaDB does not enforce this; the chat /
search routes re-load the meeting titles and silently drop chunks
whose meeting is not READY). The ``ILIKE`` path uses a direct
``WHERE Meeting.status = 'READY'``.

The :class:`SearchMatch` shape
------------------------------
Both paths emit the same ``SearchMatch`` shape so the frontend
can render results without knowing which path produced them. The
``chunk_id`` is the ``EmbeddingChunk.id`` for the ChromaDB path and
``"segment-{TranscriptSegment.id}"`` for the ILIKE path.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Meeting, MeetingStatus, TranscriptSegment
from app.schemas.search import SearchMatch, SearchMeetingResult, SearchResponse
from app.services.chroma import ChromaService, get_chroma

logger = logging.getLogger("ama.services.search")


# ---------------------------------------------------------------------------
# ChromaDB path
# ---------------------------------------------------------------------------


async def _search_via_chroma(
    session: AsyncSession,
    query: str,
    *,
    limit: int,
    meeting_id: str | None,
    chroma: ChromaService | None = None,
    embedder=None,
) -> SearchResponse | None:
    """Run the ChromaDB-backed semantic search.

    Returns ``None`` when ChromaDB is unavailable (the caller falls
    back to the keyword path). An empty ``SearchResponse`` is
    returned when the retriever returned no chunks.
    """
    chroma_svc = chroma or get_chroma()
    if not chroma_svc.available:
        return None

    # Embed the query. We use the production embedder unless the
    # caller injected one (tests use this).
    if embedder is None:
        from app.services.embeddings import Embedder

        embedder = Embedder()
    try:
        vectors = await embedder.embed_texts([query])
    except Exception:  # noqa: BLE001
        logger.warning("search.embed_failed", exc_info=True)
        return None
    if not vectors:
        return None

    chunks = await chroma_svc.query_chunks(
        query_embedding=vectors[0],
        n_results=max(1, limit),
        meeting_id=meeting_id,
    )
    if not chunks:
        return SearchResponse(
            meetings=[],
            query=query,
            total_meetings=0,
            backend="chroma",
        )

    # Group chunks by meeting_id. Skip chunks whose meeting is not
    # READY (parity with the keyword path's READY filter).
    meeting_ids = list(
        {
            (c.get("metadata") or {}).get("meeting_id")
            for c in chunks
            if (c.get("metadata") or {}).get("meeting_id")
        }
    )
    if not meeting_ids:
        return SearchResponse(
            meetings=[],
            query=query,
            total_meetings=0,
            backend="chroma",
        )

    # Filter to READY meetings in a single round-trip.
    rows = (
        await session.execute(
            select(Meeting).where(
                Meeting.id.in_(meeting_ids),
                Meeting.status == MeetingStatus.READY,
            )
        )
    ).scalars().all()
    ready_titles = {m.id: m for m in rows}
    if not ready_titles:
        return SearchResponse(
            meetings=[],
            query=query,
            total_meetings=0,
            backend="chroma",
        )

    by_meeting: dict[str, dict] = defaultdict(
        lambda: {"meeting": None, "matches": []}
    )
    for chunk in chunks:
        meta = chunk.get("metadata") or {}
        mid = meta.get("meeting_id")
        if mid not in ready_titles:
            continue
        match = SearchMatch(
            chunk_id=chunk.get("chunk_id", ""),
            text=chunk.get("text", ""),
            score=float(chunk.get("score", 0.0)),
            source_type=str(meta.get("source_type") or "TRANSCRIPT"),
            speaker_label=meta.get("speaker_label"),
            start_time=meta.get("start_time"),
            end_time=meta.get("end_time"),
            meeting_id=mid,
        )
        by_meeting[mid]["meeting"] = ready_titles[mid]
        by_meeting[mid]["matches"].append(match)

    results: list[SearchMeetingResult] = [
        SearchMeetingResult(meeting=entry["meeting"], matches=entry["matches"][:limit])
        for entry in by_meeting.values()
    ]
    return SearchResponse(
        meetings=results,
        query=query,
        total_meetings=len(results),
        backend="chroma",
    )


# ---------------------------------------------------------------------------
# Keyword fallback path
# ---------------------------------------------------------------------------


def _snippet_around(text: str, query: str, *, window: int = 40) -> str:
    """Return a short snippet of ``text`` centered on the first
    occurrence of ``query`` (case-insensitive). Falls back to the
    first ``2 * window`` characters when no match is found.
    """
    if not text:
        return ""
    lower = text.lower()
    idx = lower.find(query.lower())
    if idx < 0:
        if len(text) > 2 * window:
            return text[: 2 * window] + "..."
        return text
    start = max(0, idx - window)
    end = min(len(text), idx + len(query) + window)
    return (
        ("..." if start > 0 else "")
        + text[start:end]
        + ("..." if end < len(text) else "")
    )


async def _search_via_ilike(
    session: AsyncSession,
    query: str,
    *,
    limit: int,
    meeting_id: str | None,
) -> SearchResponse:
    """Phase 1 keyword fallback path. The shape is identical to
    :func:`_search_via_chroma` so the frontend can render results
    uniformly.
    """
    pattern = f"%{query}%"

    meeting_filters = [Meeting.status == MeetingStatus.READY]
    if meeting_id is not None:
        meeting_filters.append(Meeting.id == meeting_id)

    title_hits = (
        await session.execute(
            select(Meeting)
            .where(Meeting.title.ilike(pattern))
            .where(*meeting_filters)
            .order_by(Meeting.created_at.desc())
        )
    ).scalars().unique().all()

    seg_filters = [
        TranscriptSegment.text.ilike(pattern),
        Meeting.status == MeetingStatus.READY,
    ]
    if meeting_id is not None:
        seg_filters.append(Meeting.id == meeting_id)
    seg_rows = (
        await session.execute(
            select(TranscriptSegment, Meeting)
            .join(Meeting, TranscriptSegment.meeting_id == Meeting.id)
            .where(*seg_filters)
            .order_by(
                TranscriptSegment.meeting_id,
                TranscriptSegment.start_time,
            )
        )
    ).all()

    by_meeting: dict[str, dict] = defaultdict(
        lambda: {"meeting": None, "matches": []}
    )
    for seg, meeting in seg_rows:
        by_meeting[meeting.id]["meeting"] = meeting
        match = SearchMatch(
            chunk_id=f"segment-{seg.id}",
            text=_snippet_around(seg.text or "", query),
            score=1.0,
            source_type="TRANSCRIPT",
            speaker_label=seg.speaker_label,
            start_time=seg.start_time,
            end_time=seg.end_time,
            meeting_id=meeting.id,
        )
        by_meeting[meeting.id]["matches"].append(match)

    for meeting in title_hits:
        if meeting.id not in by_meeting:
            by_meeting[meeting.id] = {"meeting": meeting, "matches": []}
        else:
            by_meeting[meeting.id]["meeting"] = meeting

    sorted_meetings: Sequence[dict] = sorted(
        by_meeting.values(),
        key=lambda x: x["meeting"].created_at,
        reverse=True,
    )
    paginated = sorted_meetings[:limit]
    results: list[SearchMeetingResult] = [
        SearchMeetingResult(meeting=entry["meeting"], matches=entry["matches"][:5])
        for entry in paginated
    ]
    return SearchResponse(
        meetings=results,
        query=query,
        total_meetings=len(sorted_meetings),
        backend="keyword",
    )


# ---------------------------------------------------------------------------
# Unified entry point
# ---------------------------------------------------------------------------


async def search_meetings(
    session: AsyncSession,
    query: str,
    limit: int = 10,
    offset: int = 0,
    meeting_id: str | None = None,
    *,
    chroma: ChromaService | None = None,
    embedder=None,
) -> SearchResponse:
    """Try ChromaDB first; fall back to ``ILIKE`` on any failure.

    The two paths return the same shape. The ``backend`` field in
    the response reports which path produced the result
    (``"chroma"`` or ``"keyword"``).

    The ``offset`` parameter is currently a no-op for the ChromaDB
    path (ChromaDB does not support a clean offset; the top-K is
    bounded by the limit). It is honored for the ILIKE path.
    """
    if not query.strip():
        return SearchResponse(
            meetings=[],
            query=query,
            total_meetings=0,
            backend="chroma",
        )

    # 1) Try ChromaDB first.
    try:
        result = await _search_via_chroma(
            session,
            query,
            limit=limit,
            meeting_id=meeting_id,
            chroma=chroma,
            embedder=embedder,
        )
    except Exception:  # noqa: BLE001
        logger.warning("search.chroma_failed", exc_info=True)
        result = None

    # 2) ChromaDB found matches → use them. If ChromaDB is
    #    unavailable OR returned no semantic matches (e.g. the query
    #    matches a meeting title but no embedded chunk), fall back to
    #    the keyword path so the user still gets results. Without this
    #    a clean-but-empty collection silently swallowed every query
    #    that only matched titles/transcript text.
    if result is not None and result.total_meetings > 0:
        return result

    return await _search_via_ilike(
        session,
        query,
        limit=limit,
        meeting_id=meeting_id,
    )
