"""FR-12: Search route tests (Phase 7, ChromaDB-backed).

Coverage:
- ``GET /api/search`` with ChromaDB available → returns ChromaDB
  results with the FR-12 response shape.
- ``GET /api/search`` with ChromaDB unavailable → falls back to the
  PostgreSQL ``ILIKE`` keyword path.
- ``GET /api/search`` with empty ``q`` → 400.
- ``GET /api/search`` with ``meeting_id`` filter → only that
  meeting's chunks are considered.
- ``GET /api/search`` returns only ``READY`` meetings (non-READY
  meetings are silently dropped from the ChromaDB path).
"""

from __future__ import annotations

import io
from typing import Any

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import Meeting, MeetingStatus, TranscriptSegment
from app.services import chroma as chroma_module
from app.services import embeddings as emb_module
from app.services.chroma import ChromaService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_ready_meeting(
    client,
    *,
    title: str,
    segments: list[tuple[str, str, float, float]] | None = None,
    status: MeetingStatus = MeetingStatus.READY,
) -> str:
    if segments is None:
        segments = [("SPEAKER_00", "Discussed the roadmap.", 0.0, 5.0)]
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": title}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = status
        meeting.duration_seconds = 60.0
        meeting.language = "en"
        for spk, text, start, end in segments:
            session.add(
                TranscriptSegment(
                    meeting_id=meeting_id,
                    speaker_label=spk,
                    speaker_name=None,
                    start_time=start,
                    end_time=end,
                    text=text,
                    confidence=0.9,
                )
            )
        await session.commit()
    return meeting_id


def _install_mock_chroma(
    chunks_by_meeting: dict[str, list[dict[str, Any]]] | None = None,
    *,
    available: bool = True,
) -> Any:
    """Replace the global ChromaDB singleton with a mock."""
    chunks_by_meeting = chunks_by_meeting or {}

    class _MockCollection:
        def count(self):
            return 0

        def upsert(self, *, ids, embeddings, documents, metadatas):
            return None

        def delete(self, where):
            return None

        def query(self, *, query_embeddings, n_results, where=None):
            mid = (where or {}).get("meeting_id")
            if mid is not None:
                items = list(chunks_by_meeting.get(mid, []))
            else:
                items = [
                    c
                    for chunks in chunks_by_meeting.values()
                    for c in chunks
                ]
            items = items[: max(1, n_results)]
            return {
                "ids": [[c["chunk_id"] for c in items]],
                "documents": [[c["text"] for c in items]],
                "metadatas": [[c["metadata"] for c in items]],
                "distances": [[c["distance"] for c in items]],
            }

    instance = ChromaService.__new__(ChromaService)
    instance.available = available
    instance._collection = _MockCollection() if available else None
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    chroma_module._chroma = instance
    return instance


@pytest.fixture
def _fake_embedder():
    """Patch :class:`Embedder` so the search route never tries to
    import ``sentence-transformers``."""
    from app.services.embeddings import Embedder

    original_init = Embedder.__init__

    def _init(self, *args, embed_fn=None, **kwargs):
        original_init(
            self,
            *args,
            embed_fn=embed_fn
            if embed_fn is not None
            else lambda texts: [[0.1] * 4 for _ in texts],
            **kwargs,
        )

    emb_module.Embedder.__init__ = _init
    yield
    emb_module.Embedder.__init__ = original_init


# ---------------------------------------------------------------------------
# ChromaDB-backed search
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_uses_chroma_when_available(
    client, _fake_embedder
):
    """When ChromaDB is up, the response comes from the vector store
    and the ``backend`` field is ``"chroma"``."""
    meeting_id = await _create_ready_meeting(
        client, title="Search chroma", segments=[("A", "Ship v2.", 0.0, 2.0)]
    )
    chunks = [
        {
            "chunk_id": "c1",
            "text": "Ship v2.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "A",
                "start_time": 0.0,
                "end_time": 2.0,
                "chunk_index": 0,
            },
            "distance": 0.1,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.get("/api/search", params={"q": "v2"})
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "chroma"
    assert body["total_meetings"] == 1
    assert body["meetings"][0]["meeting"]["id"] == meeting_id
    assert body["meetings"][0]["matches"][0]["chunk_id"] == "c1"


@pytest.mark.asyncio
async def test_search_returns_only_ready_meetings(
    client, _fake_embedder
):
    """Non-READY meetings are excluded from the ChromaDB path.

    The mock ChromaDB returns chunks for both meetings. The service
    is responsible for filtering out non-READY meetings.
    """
    ready_id = await _create_ready_meeting(
        client, title="Ready", segments=[("A", "x", 0.0, 1.0)]
    )
    processing_id = await _create_ready_meeting(
        client, title="Processing", status=MeetingStatus.PROCESSING,
        segments=[("A", "x", 0.0, 1.0)],
    )
    chunks = {
        ready_id: [
            {
                "chunk_id": "c1",
                "text": "x",
                "metadata": {
                    "meeting_id": ready_id,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
        processing_id: [
            {
                "chunk_id": "c2",
                "text": "x",
                "metadata": {
                    "meeting_id": processing_id,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
    }
    _install_mock_chroma(chunks)

    response = await client.get("/api/search", params={"q": "x"})
    assert response.status_code == 200
    body = response.json()
    meeting_ids = {m["meeting"]["id"] for m in body["meetings"]}
    assert ready_id in meeting_ids
    assert processing_id not in meeting_ids


@pytest.mark.asyncio
async def test_search_filters_by_meeting_id(client, _fake_embedder):
    """With ``meeting_id`` filter, only that meeting's chunks are
    returned (the mock enforces this via the ``where`` filter)."""
    m1 = await _create_ready_meeting(
        client, title="M1", segments=[("A", "first", 0.0, 1.0)]
    )
    m2 = await _create_ready_meeting(
        client, title="M2", segments=[("B", "second", 0.0, 1.0)]
    )
    chunks = {
        m1: [
            {
                "chunk_id": "c1",
                "text": "first",
                "metadata": {
                    "meeting_id": m1,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
        m2: [
            {
                "chunk_id": "c2",
                "text": "second",
                "metadata": {
                    "meeting_id": m2,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "B",
                    "start_time": 0.0,
                    "end_time": 1.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
    }
    _install_mock_chroma(chunks)

    response = await client.get(
        "/api/search", params={"q": "anything", "meeting_id": m1}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total_meetings"] == 1
    assert body["meetings"][0]["meeting"]["id"] == m1


# ---------------------------------------------------------------------------
# Fallback to ILIKE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_falls_back_to_ilike_when_chroma_unavailable(client):
    """When ChromaDB is unavailable, the route falls back to the
    PostgreSQL ``ILIKE`` keyword search. The ``backend`` field is
    ``"keyword"``."""
    # Mark ChromaDB as unavailable.
    _install_mock_chroma({}, available=False)

    # Seed two meetings with a transcript segment that contains
    # the search term.
    await _create_ready_meeting(
        client, title="Quarterly Review",
        segments=[("A", "Discussed the roadmap", 0.0, 1.0)],
    )
    await _create_ready_meeting(
        client, title="Standup",
        segments=[("A", "Shipped feature X", 0.0, 1.0)],
    )

    response = await client.get("/api/search", params={"q": "roadmap"})
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "keyword"
    titles = {m["meeting"]["title"] for m in body["meetings"]}
    assert "Quarterly Review" in titles
    assert "Standup" not in titles


@pytest.mark.asyncio
async def test_search_falls_back_to_ilike_when_chroma_query_raises(
    client, monkeypatch, _fake_embedder
):
    """When ChromaDB throws on query, the route falls back to
    ``ILIKE`` (the service catches the exception)."""
    from app.services import search as search_service

    # Seed the DB so the ILIKE path has something to find.
    await _create_ready_meeting(
        client, title="Fallback", segments=[("A", "matched text", 0.0, 1.0)]
    )

    # Force the ChromaDB path to raise so the service falls back.
    class _RaisingCollection:
        def count(self):
            return 0

        def upsert(self, *, ids, embeddings, documents, metadatas):
            return None

        def delete(self, where):
            return None

        def query(self, **kwargs):
            raise RuntimeError("chroma is down")

    instance = ChromaService.__new__(ChromaService)
    instance.available = True
    instance._collection = _RaisingCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    monkeypatch.setattr(search_service, "get_chroma", lambda: instance)

    response = await client.get("/api/search", params={"q": "matched"})
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "keyword"
    titles = {m["meeting"]["title"] for m in body["meetings"]}
    assert "Fallback" in titles


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_400_when_q_empty(client):
    response = await client.get("/api/search", params={"q": ""})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "EMPTY_QUERY"


@pytest.mark.asyncio
async def test_search_400_when_q_whitespace_only(client):
    response = await client.get("/api/search", params={"q": "   "})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "EMPTY_QUERY"


@pytest.mark.asyncio
async def test_search_chroma_response_shape_includes_required_fields(
    client, _fake_embedder
):
    """The ChromaDB response shape includes the FR-12 fields:
    meeting_id, chunk_id, text, score, source_type, speaker_label,
    start_time, end_time, meeting_id."""
    meeting_id = await _create_ready_meeting(
        client, title="Shape",
        segments=[("A", "Some text.", 0.0, 2.0)],
    )
    chunks = [
        {
            "chunk_id": "chunk-shape",
            "text": "Some text.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "A",
                "start_time": 0.0,
                "end_time": 2.0,
                "chunk_index": 0,
            },
            "distance": 0.0,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.get("/api/search", params={"q": "anything"})
    body = response.json()
    assert body["meetings"]
    match = body["meetings"][0]["matches"][0]
    for key in (
        "chunk_id",
        "text",
        "score",
        "source_type",
        "speaker_label",
        "start_time",
        "end_time",
        "meeting_id",
    ):
        assert key in match, f"missing key in match: {key}"
    assert match["meeting_id"] == meeting_id
    assert match["source_type"] == "TRANSCRIPT"
    assert match["speaker_label"] == "A"
    assert match["start_time"] == 0.0
    assert match["end_time"] == 2.0
    assert isinstance(match["score"], (int, float))
