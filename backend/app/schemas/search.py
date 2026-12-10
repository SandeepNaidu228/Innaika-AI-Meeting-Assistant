"""Pydantic schemas for the search + chat response shapes.

The Phase 7 search response is a near-superset of the Phase 1
keyword-fallback shape — the only addition is ``source_type`` and
the replacement of ``segment`` with the generic ``chunk_id`` /
``text`` pair (the row may come from ChromaDB rather than from
``TranscriptSegment``).
"""

from pydantic import BaseModel, Field

from app.schemas.meeting import MeetingRead


class SearchRequest(BaseModel):
    q: str = Field(..., min_length=1)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    meeting_id: str | None = None


class SearchMatch(BaseModel):
    """A single search hit.

    Phase 7 (FR-12) shape: the hit may come from ChromaDB
    (a chunk from the embedding pipeline) or from the PostgreSQL
    ``ILIKE`` fallback (a ``TranscriptSegment``). The two are
    normalized to the same shape by the route.

    ``chunk_id`` is the ``EmbeddingChunk.id`` (UUID) for the
    ChromaDB path; for the ``ILIKE`` fallback it is a synthesized
    ``"segment-{TranscriptSegment.id}"`` string so the frontend can
    treat hits uniformly.
    """

    chunk_id: str
    text: str
    score: float
    source_type: str
    speaker_label: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    meeting_id: str


class SearchMeetingResult(BaseModel):
    meeting: MeetingRead
    matches: list[SearchMatch]


class SearchResponse(BaseModel):
    meetings: list[SearchMeetingResult]
    query: str
    total_meetings: int
    # ``backend`` reports which path produced the response:
    # ``"chroma"`` (the FR-12 happy path) or ``"keyword"`` (the
    # fallback when ChromaDB is unavailable).
    backend: str = "chroma"
