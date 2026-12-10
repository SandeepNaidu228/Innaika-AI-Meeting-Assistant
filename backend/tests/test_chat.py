"""FR-13: RAG chat route tests (Phase 7).

Coverage:
- ``POST /api/chat`` with empty question → 400.
- ``POST /api/chat`` with Ollama down → 503.
- ``POST /api/chat`` with no chunks retrieved → 200 with the spec
  fallback answer + empty citations.
- ``POST /api/chat`` with chunks retrieved → 200 with the
  LLM-generated answer + citations.
- The citation format includes ``meeting_id``, ``meeting_title``,
  ``start_time``, ``end_time``, ``speaker_label``, ``source_type``,
  ``score``.
- The LLM system prompt instructs grounding in the context.
- With ``meeting_id`` filter, only that meeting's chunks are
  retrieved.
"""

from __future__ import annotations

import io
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    Meeting,
    MeetingStatus,
    TranscriptSegment,
)
from app.services import llm as llm_module
from tests._llm_mock import build_llm_mock_handler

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
    title: str = "Chat AC",
    segments: list[tuple[str, str, float, float]] | None = None,
) -> str:
    """Create a meeting, mark it READY, attach the given segments.

    ``segments`` is a list of ``(speaker_label, text, start, end)``
    tuples. Defaults to one segment.
    """
    if segments is None:
        segments = [("SPEAKER_00", "We discussed the Q3 roadmap.", 0.0, 5.0)]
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
        meeting.status = MeetingStatus.READY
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


def _install_mock_chroma(chunks_by_meeting: dict[str, list[dict[str, Any]]]):
    """Replace the global ChromaDB service with a mock that returns
    the configured chunks for each meeting.

    The mock also stores every metadata dict that was passed to
    ``upsert`` so tests can assert the chunk-metadata contract.
    """
    from app.services import chroma as chroma_module
    from app.services.chroma import ChromaService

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
                items = chunks_by_meeting.get(mid, [])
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
    instance.available = True
    instance._collection = _MockCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    chroma_module._chroma = instance
    return instance


def _mock_ollama_text(answer: str = "The team agreed to ship v2 by Q3."):
    """Inject a ``MockTransport`` serving both the Ollama and Gemini
    LLM endpoints (probe + generation), so the chat route works under
    either ``LLM_PROVIDER``. Returns the AsyncClient so the caller can
    install it.
    """
    captured: dict[str, Any] = {}
    handler = build_llm_mock_handler(captured, answer=answer)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), captured


@pytest.fixture
def _fake_embedder():
    """Patch :class:`app.services.embeddings.Embedder` so the
    sentence-transformers import is never attempted in tests.

    The fake encoder returns a constant vector so the retriever's
    similarity math is deterministic (we still need ChromaDB to
    return the configured chunks for the test to pass).
    """
    from app.services import embeddings as emb_module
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


@pytest.fixture
def _ollama_text(_fake_embedder):
    """Fixture: install a MockTransport that serves ``/api/generate``
    with a canned answer; restore on teardown. Also patches the
    Embedder so the chat route never tries to import
    ``sentence-transformers``."""
    client, captured = _mock_ollama_text()
    llm_module.set_http_client(client)
    yield captured
    llm_module.set_http_client(None)


# ---------------------------------------------------------------------------
# 400 / 503 / fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_400_when_question_empty(client):
    response = await client.post("/api/chat", json={"question": ""})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "EMPTY_QUESTION"


@pytest.mark.asyncio
async def test_chat_400_when_question_whitespace_only(client):
    response = await client.post("/api/chat", json={"question": "   "})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "EMPTY_QUESTION"


@pytest.mark.asyncio
async def test_chat_503_when_ollama_down(client, monkeypatch):
    """When Ollama's ``/api/tags`` probe returns non-2xx, the route
    returns 503 ``OLLAMA_UNAVAILABLE``."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="ollama down")

    transport = httpx.MockTransport(handler)
    llm_module.set_http_client(httpx.AsyncClient(transport=transport))
    try:
        response = await client.post(
            "/api/chat", json={"question": "What was discussed?"}
        )
        assert response.status_code == 503
        body = response.json()
        assert body["error"]["code"] == "OLLAMA_UNAVAILABLE"
    finally:
        llm_module.set_http_client(None)


@pytest.mark.asyncio
async def test_chat_200_fallback_when_no_chunks(
    client, monkeypatch, _ollama_text
):
    """When ChromaDB has no relevant chunks, the route returns 200
    with the spec fallback answer and empty citations.

    We install a mock ChromaDB that returns no chunks.
    """
    _install_mock_chroma({})

    response = await client.post(
        "/api/chat", json={"question": "What was discussed?"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    assert "couldn't find anything about that" in body["answer"]
    assert body["citations"] == []


# ---------------------------------------------------------------------------
# Phase 8 polish (N5): ChromaDB error → fallback answer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_200_fallback_when_chroma_query_raises(
    client, monkeypatch, _ollama_text
):
    """N5: When ChromaDB raises an exception (transient network
    error, disk full, malformed query), the chat route returns
    200 with the spec fallback answer + empty citations rather
    than a 500. Parity with the search route's ILIKE fallback.
    """
    from app.services import chroma as chroma_module
    from app.services.chroma import ChromaService

    class _RaisingCollection:
        def count(self):
            return 0

        def upsert(self, *, ids, embeddings, documents, metadatas):
            return None

        def delete(self, where):
            return None

        def query(self, **kwargs):  # noqa: ARG002
            raise RuntimeError("chroma is down")

    instance = ChromaService.__new__(ChromaService)
    instance.available = True
    instance._collection = _RaisingCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    chroma_module._chroma = instance

    response = await client.post(
        "/api/chat", json={"question": "What was discussed?"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    # Exact fallback string (natural + honest, API shape unchanged).
    assert body["answer"] == "I couldn't find anything about that in this meeting."
    assert body["citations"] == []


# ---------------------------------------------------------------------------
# Happy path with citations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_200_with_answer_and_citations_when_chunks_found(
    client, monkeypatch, _ollama_text
):
    """When chunks are retrieved, the LLM-generated answer is
    returned along with the per-chunk citations."""
    meeting_id = await _create_ready_meeting(
        client, title="Chat happy", segments=[("ALICE", "Ship v2.", 0.0, 2.0)]
    )
    # Install mock ChromaDB with one chunk.
    chunks = [
        {
            "chunk_id": "chunk-1",
            "text": "Ship v2.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "ALICE",
                "start_time": 0.0,
                "end_time": 2.0,
                "chunk_index": 0,
            },
            "distance": 0.1,  # → score = 1/(1+0.1) = 0.909
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post(
        "/api/chat",
        json={"question": "When do we ship v2?", "top_k": 5},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    # The LLM answer from the mock is returned.
    assert "v2" in body["answer"]
    # At least one citation is returned.
    assert len(body["citations"]) == 1
    c = body["citations"][0]
    for key in (
        "meeting_id",
        "meeting_title",
        "chunk_id",
        "text",
        "source_type",
        "speaker_label",
        "start_time",
        "end_time",
        "score",
    ):
        assert key in c, f"missing citation key: {key}"
    assert c["meeting_id"] == meeting_id
    assert c["meeting_title"] == "Chat happy"
    assert c["source_type"] == "TRANSCRIPT"
    assert c["speaker_label"] == "ALICE"
    assert c["start_time"] == 0.0
    assert c["end_time"] == 2.0
    assert c["score"] > 0.0


# ---------------------------------------------------------------------------
# Multi-turn conversation history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_history_threaded_into_prompt(
    client, monkeypatch, _ollama_text
):
    """When ``history`` is provided, the prior Q&A turns appear in the
    LLM prompt as a labeled conversation block (multi-turn follow-ups),
    while the question + retrieved chunks stay in the prompt too."""
    meeting_id = await _create_ready_meeting(
        client, title="History test", segments=[("ALICE", "Ship v2 by Friday.", 0.0, 2.0)]
    )
    chunks = [
        {
            "chunk_id": "chunk-hist",
            "text": "Ship v2 by Friday.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "ALICE",
                "start_time": 0.0,
                "end_time": 2.0,
                "chunk_index": 0,
            },
            "distance": 0.1,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post(
        "/api/chat",
        json={
            "question": "Did they set a date?",
            "history": [
                {"role": "user", "content": "What's the plan for v2?"},
                {"role": "assistant", "content": "The team is shipping v2."},
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    user_prompt = _ollama_text.get("prompt") or ""
    # The conversation block is present and labeled.
    assert "CONVERSATION SO FAR" in user_prompt
    assert "What's the plan for v2?" in user_prompt
    assert "The team is shipping v2." in user_prompt
    # Retrieval still ran and grounded the answer: the chunk text and
    # the current question are both in the prompt.
    assert "Ship v2 by Friday." in user_prompt
    assert "Did they set a date?" in user_prompt
    assert "USER QUESTION" in user_prompt


@pytest.mark.asyncio
async def test_chat_without_history_is_unchanged(
    client, monkeypatch, _ollama_text
):
    """Backward compatibility: a request without ``history`` produces
    the same prompt shape as before (no conversation block)."""
    meeting_id = await _create_ready_meeting(client, title="No history")
    chunks = [
        {
            "chunk_id": "chunk-nh",
            "text": "Ship v2.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "SPEAKER_00",
                "start_time": 0.0,
                "end_time": 5.0,
                "chunk_index": 0,
            },
            "distance": 0.2,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post(
        "/api/chat", json={"question": "When?"}
    )
    assert response.status_code == 200
    user_prompt = _ollama_text.get("prompt") or ""
    assert "CONVERSATION SO FAR" not in user_prompt
    assert "When?" in user_prompt


# ---------------------------------------------------------------------------
# System prompt contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_system_prompt_grounding_instruction(
    client, monkeypatch, _ollama_text
):
    """The LLM system prompt instructs the model to ground its answer
    in the retrieved context (per spec §4 FR-13)."""
    meeting_id = await _create_ready_meeting(client, title="Prompt test")
    chunks = [
        {
            "chunk_id": "chunk-prompt",
            "text": "Ship v2.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "SPEAKER_00",
                "start_time": 0.0,
                "end_time": 5.0,
                "chunk_index": 0,
            },
            "distance": 0.2,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post(
        "/api/chat", json={"question": "When?"}
    )
    assert response.status_code == 200
    system_prompt = _ollama_text.get("system") or ""
    # The prompt must instruct grounding in the retrieved context and
    # citing the source meeting + timestamp (rag._SYSTEM_PROMPT).
    assert "ONLY use information found in the supplied Context" in system_prompt
    assert "If timestamps exist, mention them naturally" in system_prompt
    assert "NEVER use outside knowledge" in system_prompt
    # The user prompt includes the chunk text and the question under
    # the USER QUESTION section header.
    user_prompt = _ollama_text.get("prompt") or ""
    assert "Ship v2." in user_prompt
    assert "When?" in user_prompt
    assert "USER QUESTION" in user_prompt
    # The user prompt also includes the chunk-context prefix.
    assert "Chat happy" in user_prompt or "Prompt test" in user_prompt


# ---------------------------------------------------------------------------
# meeting_id filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_dedupes_identical_chunks_across_meetings(
    client, monkeypatch, _ollama_text
):
    """The same source audio uploaded as several meetings produces
    identical chunk text. Retrieval must dedupe so a vague question
    does not fill its top-k with 4 copies of one chunk."""
    m1 = await _create_ready_meeting(
        client, title="M1", segments=[("A", "Ship v2 by Friday.", 0.0, 2.0)]
    )
    m2 = await _create_ready_meeting(
        client, title="M2", segments=[("B", "Ship v2 by Friday.", 0.0, 2.0)]
    )
    m3 = await _create_ready_meeting(
        client, title="M3", segments=[("C", "Ship v2 by Friday.", 0.0, 2.0)]
    )

    def _chunk(meeting_id: str, chunk_id: str) -> dict[str, Any]:
        return {
            "chunk_id": chunk_id,
            "text": "Ship v2 by Friday.",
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

    _install_mock_chroma(
        {
            m1: [_chunk(m1, "c1")],
            m2: [_chunk(m2, "c2")],
            m3: [_chunk(m3, "c3")],
        }
    )

    response = await client.post(
        "/api/chat", json={"question": "When is v2 shipping?"}
    )
    assert response.status_code == 200
    body = response.json()
    # Three identical chunks across three meetings collapse into ONE
    # citation (the highest-scoring copy).
    assert len(body["citations"]) == 1
    assert body["citations"][0]["text"] == "Ship v2 by Friday."


@pytest.mark.asyncio
async def test_chat_keeps_same_meeting_repeated_text_at_different_times(
    client, monkeypatch, _ollama_text
):
    """A sentence repeated within ONE meeting at different timestamps
    is NOT collapsed — each occurrence is a valid citation with its
    own timestamp."""
    m1 = await _create_ready_meeting(
        client, title="M1", segments=[("A", "Ship v2 by Friday.", 0.0, 2.0)]
    )
    _install_mock_chroma(
        {
            m1: [
                {
                    "chunk_id": "c1",
                    "text": "Ship v2 by Friday.",
                    "metadata": {
                        "meeting_id": m1,
                        "source_type": "TRANSCRIPT",
                        "speaker_label": "A",
                        "start_time": 0.0,
                        "end_time": 2.0,
                        "chunk_index": 0,
                    },
                    "distance": 0.1,
                },
                {
                    "chunk_id": "c2",
                    "text": "Ship v2 by Friday.",
                    "metadata": {
                        "meeting_id": m1,
                        "source_type": "TRANSCRIPT",
                        "speaker_label": "A",
                        "start_time": 30.0,
                        "end_time": 32.0,
                        "chunk_index": 1,
                    },
                    "distance": 0.2,
                },
            ]
        }
    )

    response = await client.post(
        "/api/chat", json={"question": "When is v2 shipping?"}
    )
    assert response.status_code == 200
    body = response.json()
    # Same meeting → both occurrences kept (distinct timestamps).
    assert len(body["citations"]) == 2
    starts = sorted(c["start_time"] for c in body["citations"])
    assert starts == [0.0, 30.0]


@pytest.mark.asyncio
async def test_chat_filters_by_meeting_id(
    client, monkeypatch, _ollama_text
):
    """When ``meeting_id`` is provided, only that meeting's chunks
    are considered. The mock ChromaDB applies the filter so we
    observe the contract end-to-end."""
    m1 = await _create_ready_meeting(
        client, title="M1", segments=[("A", "First meeting.", 0.0, 2.0)]
    )
    m2 = await _create_ready_meeting(
        client, title="M2", segments=[("B", "Second meeting.", 0.0, 2.0)]
    )

    chunks_by_meeting = {
        m1: [
            {
                "chunk_id": "c1",
                "text": "First meeting.",
                "metadata": {
                    "meeting_id": m1,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 2.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
        m2: [
            {
                "chunk_id": "c2",
                "text": "Second meeting.",
                "metadata": {
                    "meeting_id": m2,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "B",
                    "start_time": 0.0,
                    "end_time": 2.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
    }
    _install_mock_chroma(chunks_by_meeting)

    # Without a meeting_id, the chat should return citations from
    # both meetings (or however the mock serves them). With
    # meeting_id=m1, only the m1 chunk is in the response.
    response = await client.post(
        "/api/chat",
        json={"question": "What was discussed?", "meeting_id": m1},
    )
    assert response.status_code == 200
    body = response.json()
    for citation in body["citations"]:
        assert citation["meeting_id"] == m1
        assert "First meeting" in citation["text"]


# ---------------------------------------------------------------------------
# Citation format details
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_citation_includes_all_required_fields(
    client, monkeypatch, _ollama_text
):
    """A unit test pinning the citation shape: meeting_id,
    meeting_title, chunk_id, text, source_type, speaker_label,
    start_time, end_time, score."""
    meeting_id = await _create_ready_meeting(
        client, title="Citation shape"
    )
    chunks = [
        {
            "chunk_id": "chunk-shape",
            "text": "Some text.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "DECISION",
                "speaker_label": None,
                "start_time": None,
                "end_time": None,
                "chunk_index": 0,
            },
            "distance": 0.0,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post("/api/chat", json={"question": "Why?"})
    body = response.json()
    assert body["status"] == "OK"
    assert len(body["citations"]) == 1
    c = body["citations"][0]
    # All required fields are present (per the spec §4 FR-13 and
    # §11.7 AC #32).
    for key in (
        "meeting_id",
        "meeting_title",
        "chunk_id",
        "text",
        "source_type",
        "speaker_label",
        "start_time",
        "end_time",
        "score",
    ):
        assert key in c, f"missing key: {key}"
    # The score is a float.
    assert isinstance(c["score"], (int, float))
    # DECISION chunks have null speaker_label.
    assert c["source_type"] == "DECISION"
    assert c["speaker_label"] is None
