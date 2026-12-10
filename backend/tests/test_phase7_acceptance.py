"""Phase 7 acceptance tests (FR-12, FR-13, FR-21, §11.7).

These tests pin the §11.7 acceptance criteria #28-#33:

- AC #28: The embedding pipeline is triggered after a meeting's
  ``Summary`` is generated. Chunks are created per the rules in
  FR-21 and stored in ``embedding_chunks`` + ChromaDB.
- AC #29: ``GET /api/search?q=...`` now queries ChromaDB and returns
  the same response shape as Phase 1's keyword fallback. Only
  ``READY`` meetings are searchable.
- AC #30: ``POST /api/chat`` returns
  ``{answer, status: "OK", citations: [...]}`` with at least one
  citation when chunks were retrieved. The answer prompt instructs
  the LLM to ground itself in the retrieved context.
- AC #31: With no relevant chunks (similarity below threshold), the
  answer is the spec fallback message and citations is ``[]``.
- AC #32: A unit test asserts the citation format includes
  ``meeting_id``, ``meeting_title``, ``start_time``, ``end_time``,
  ``speaker_label`` (where applicable), and ``source_type``.
- AC #33: The embedding job is re-triggered on
  ``PATCH /api/meetings/{id}/segments/{segment_id}`` for the
  affected meeting.
"""

from __future__ import annotations

import io
import json
from datetime import datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    EmbeddingChunk,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.services import embeddings as emb_module
from app.services import llm as llm_module
from app.services.chroma import ChromaService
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


async def _create_ready_meeting_with_summary(
    client,
    *,
    title: str = "AC7",
    segments: list[tuple[str, str, float, float]] | None = None,
    summary_text: str = "The team agreed to ship v2 by Q3.",
    decisions: list[str] | None = None,
    next_steps: list[str] | None = None,
) -> str:
    if segments is None:
        segments = [("A", "Ship v2.", 0.0, 2.0)]
    import uuid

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
        session.add(
            Summary(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                executive_summary=summary_text,
                key_points=None,
                decisions=json.dumps(decisions or []),
                risks=None,
                next_steps=json.dumps(next_steps or []),
                model="llama3",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        await session.commit()
    return meeting_id


def _install_mock_chroma(
    chunks_by_meeting: dict[str, list[dict[str, Any]]] | None = None,
) -> Any:
    """Replace the global ChromaDB singleton with a recording mock."""
    from app.services import chroma as chroma_module

    state: dict[str, Any] = {"upserts": [], "deletes": []}
    # Default to empty so the inner ``query`` method can see it.
    chunks = chunks_by_meeting if chunks_by_meeting is not None else {}

    class _MockCollection:
        def count(self):
            return len(state["upserts"])

        def upsert(self, *, ids, embeddings, documents, metadatas):
            state["upserts"].append(
                {
                    "ids": ids,
                    "embeddings": embeddings,
                    "documents": documents,
                    "metadatas": metadatas,
                }
            )

        def delete(self, where):
            state["deletes"].append(where)

        def query(self, *, query_embeddings, n_results, where=None):
            mid = (where or {}).get("meeting_id")
            if mid is not None:
                items = list(chunks.get(mid, []))
            else:
                items = [c for cs in chunks.values() for c in cs]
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
    instance._state = state  # type: ignore[attr-defined]
    chroma_module._chroma = instance
    return instance


def _fake_embedder_init():
    """Return a patch that makes the Embedder skip the
    sentence-transformers import."""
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

    return original_init, _init


@pytest.fixture
def _fake_embedder():
    original_init, new_init = _fake_embedder_init()
    emb_module.Embedder.__init__ = new_init
    yield
    emb_module.Embedder.__init__ = original_init


@pytest.fixture
def _ollama_text():
    """Inject a MockTransport serving both the Ollama and Gemini LLM
    endpoints (probe + generation) with 2xx responses, so the tests
    pass under either ``LLM_PROVIDER``. Returns a dict that captures
    the system + user prompts for assertion."""
    captured: dict[str, Any] = {}
    handler = build_llm_mock_handler(captured, answer="Mocked answer.")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm_module.set_http_client(client)
    yield captured
    llm_module.set_http_client(None)


# ---------------------------------------------------------------------------
# AC #28 — embedding pipeline triggered after summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac28_embed_meeting_creates_chunks_and_writes_to_chroma(
    client, monkeypatch, _fake_embedder
):
    """AC #28: the embedding pipeline produces chunks per the FR-21
    rules and stores them in ``embedding_chunks`` + ChromaDB."""
    meeting_id = await _create_ready_meeting_with_summary(
        client,
        title="AC28",
        segments=[("A", "We ship v2.", 0.0, 2.0)],
        decisions=["Adopt v2 spec"],
        next_steps=["Draft RFC by Friday"],
    )
    mock = _install_mock_chroma()
    from app.services.embeddings import Embedder, embed_meeting

    enc = Embedder(embed_fn=lambda texts: [[0.1] * 4 for _ in texts])
    created = await embed_meeting(meeting_id, embedder=enc)
    # 1 transcript chunk + 1 SUMMARY + 1 DECISION + 1 ACTION_ITEM = 4
    assert created == 4

    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    # 4 rows persisted.
    assert len(rows) == 4
    by_type: dict[str, int] = {}
    for row in rows:
        by_type[row.source_type.value] = by_type.get(row.source_type.value, 0) + 1
    assert by_type["TRANSCRIPT"] == 1
    assert by_type["SUMMARY"] == 1
    assert by_type["DECISION"] == 1
    assert by_type["ACTION_ITEM"] == 1

    # ChromaDB upserted all 4 chunks.
    upserts = mock._state["upserts"]  # type: ignore[attr-defined]
    assert len(upserts) == 4
    for u in upserts:
        for meta in u["metadatas"]:
            for key in (
                "meeting_id",
                "source_type",
                "speaker_label",
                "start_time",
                "end_time",
                "chunk_index",
            ):
                assert key in meta

    # A SUCCESS ``JobRun(EMBED)`` was written.
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMBED,
                )
            )
        ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == JobStatus.SUCCESS


# ---------------------------------------------------------------------------
# AC #29 — search uses ChromaDB
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac29_search_uses_chroma_and_only_ready_meetings(
    client, _fake_embedder
):
    """AC #29: ``GET /api/search?q=...`` queries ChromaDB and returns
    the same response shape as Phase 1's keyword fallback. Only
    ``READY`` meetings are searchable."""
    ready_id = await _create_ready_meeting_with_summary(
        client, title="Ready28", segments=[("A", "roadmap", 0.0, 2.0)]
    )
    processing_id = await _create_ready_meeting_with_summary(
        client, title="Processing28",
        segments=[("A", "roadmap", 0.0, 2.0)],
    )
    # Mark the second meeting as PROCESSING (the helper makes it READY).
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(
                select(Meeting).where(Meeting.id == processing_id)
            )
        ).scalar_one()
        meeting.status = MeetingStatus.PROCESSING
        await session.commit()

    chunks = {
        ready_id: [
            {
                "chunk_id": "c-ready",
                "text": "roadmap",
                "metadata": {
                    "meeting_id": ready_id,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 2.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
        processing_id: [
            {
                "chunk_id": "c-processing",
                "text": "roadmap",
                "metadata": {
                    "meeting_id": processing_id,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": "A",
                    "start_time": 0.0,
                    "end_time": 2.0,
                    "chunk_index": 0,
                },
                "distance": 0.1,
            }
        ],
    }
    _install_mock_chroma(chunks)

    response = await client.get("/api/search", params={"q": "roadmap"})
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "chroma"
    ids = {m["meeting"]["id"] for m in body["meetings"]}
    assert ready_id in ids
    assert processing_id not in ids


# ---------------------------------------------------------------------------
# AC #30 — chat returns the FR-13 response shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac30_chat_returns_answer_and_citations(
    client, _ollama_text, _fake_embedder
):
    """AC #30: chat returns ``{answer, status: "OK", citations: [...]}``
    with at least one citation when chunks were retrieved. The
    answer prompt instructs the LLM to ground itself in the
    retrieved context."""
    meeting_id = await _create_ready_meeting_with_summary(
        client, title="AC30", segments=[("A", "Ship v2.", 0.0, 2.0)]
    )
    chunks = [
        {
            "chunk_id": "c30",
            "text": "Ship v2.",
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

    response = await client.post("/api/chat", json={"question": "When?"})
    body = response.json()
    assert body["status"] == "OK"
    assert body["answer"] == "Mocked answer."
    assert len(body["citations"]) >= 1
    # System prompt instructs grounding.
    sys_prompt = _ollama_text.get("system") or ""
    assert "ONLY use information found in the supplied Context" in sys_prompt
    assert "NEVER use outside knowledge" in sys_prompt
    # User prompt includes the chunk + the question.
    user_prompt = _ollama_text.get("prompt") or ""
    assert "Ship v2." in user_prompt
    assert "When?" in user_prompt
    assert "USER QUESTION" in user_prompt


# ---------------------------------------------------------------------------
# AC #31 — no relevant chunks → fallback answer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac31_chat_fallback_when_no_chunks(
    client, _ollama_text, _fake_embedder
):
    """AC #31: with no relevant chunks (similarity below threshold),
    the answer is the honest fallback message and citations is empty."""
    _install_mock_chroma({})  # no chunks for any meeting

    response = await client.post(
        "/api/chat", json={"question": "Anything?"}
    )
    body = response.json()
    assert body["status"] == "OK"
    assert "couldn't find anything about that" in body["answer"]
    assert body["citations"] == []


# ---------------------------------------------------------------------------
# AC #32 — citation format
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac32_chat_citation_includes_all_required_fields(
    client, _ollama_text, _fake_embedder
):
    """AC #32: the citation format includes ``meeting_id``,
    ``meeting_title``, ``start_time``, ``end_time``,
    ``speaker_label``, and ``source_type`` (and ``chunk_id``,
    ``text``, ``score`` per the FR-13 spec)."""
    meeting_id = await _create_ready_meeting_with_summary(
        client, title="Citation", segments=[("Alice", "Ship v2.", 0.0, 5.0)]
    )
    chunks = [
        {
            "chunk_id": "c32",
            "text": "Ship v2.",
            "metadata": {
                "meeting_id": meeting_id,
                "source_type": "TRANSCRIPT",
                "speaker_label": "Alice",
                "start_time": 0.0,
                "end_time": 5.0,
                "chunk_index": 0,
            },
            "distance": 0.0,
        }
    ]
    _install_mock_chroma({meeting_id: chunks})

    response = await client.post(
        "/api/chat", json={"question": "When do we ship?"}
    )
    body = response.json()
    assert body["status"] == "OK"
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
    assert c["meeting_title"] == "Citation"
    assert c["source_type"] == "TRANSCRIPT"
    assert c["speaker_label"] == "Alice"
    assert c["start_time"] == 0.0
    assert c["end_time"] == 5.0


# ---------------------------------------------------------------------------
# AC #33 — re-embed on PATCH /segments/{id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac33_patch_segment_triggers_reembed(
    client, monkeypatch, _fake_embedder
):
    """AC #33: ``PATCH /api/meetings/{id}/segments/{id}`` triggers a
    re-embed for the affected meeting.

    We invoke the route's enqueue helper directly (the
    ``BackgroundTasks`` runs after the response is returned, so we
    bypass the asyncio scheduling by calling the helper manually).
    """
    meeting_id = await _create_ready_meeting_with_summary(
        client, title="AC33", segments=[("A", "Original text.", 0.0, 1.0)]
    )
    # Find the segment.
    factory = get_session_factory()
    async with factory() as session:
        segs = (
            await session.execute(
                select(TranscriptSegment).where(
                    TranscriptSegment.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    assert segs, "expected at least one transcript segment for AC33"

    # Mock the embeddings service so we can observe the call.
    from app.services import embeddings as emb_module

    calls: list[str] = []
    original = emb_module.embed_meeting

    async def _spy(mid, *args, **kwargs):
        calls.append(mid)
        return await original(mid, *args, **kwargs)

    monkeypatch.setattr(emb_module, "embed_meeting", _spy)

    # Mock ChromaDB so the spy doesn't fail.
    _install_mock_chroma()

    # Call the route's enqueue helper directly.
    from app.api.routes.transcript import (
        _enqueue_reembed_after_transcript_edit,
    )
    await _enqueue_reembed_after_transcript_edit(meeting_id)

    # The spy was called with the meeting_id.
    assert meeting_id in calls

    # A fresh ``JobRun(EMBED)`` was written for the re-embed.
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMBED,
                )
            )
        ).scalars().all()
    assert len(runs) >= 1


# ---------------------------------------------------------------------------
# Pipeline hook wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_hook_runs_after_summary_when_enabled(
    client, monkeypatch, _fake_embedder
):
    """The pipeline invokes ``_run_embeddings_after_summary`` after
    a successful summary. We assert the spy is called when
    ``ENABLE_EMBEDDINGS_PIPELINE=true``."""
    meeting_id = await _create_ready_meeting_with_summary(
        client, title="Pipeline hook"
    )

    calls: list[str] = []

    async def _spy(mid: str) -> None:
        calls.append(mid)
        return None

    monkeypatch.setattr(
        "app.pipeline._run_embeddings_after_summary", _spy
    )

    # Patch the pipeline's pre-hooks so the inner work is skipped.
    async def _noop_inner(*args, **kwargs):
        return None

    async def _noop_summary(mid: str) -> None:
        return None

    monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
    monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)

    # Mark the meeting as PROCESSING so the pipeline runs.
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.UPLOADED
        await session.commit()

    from app.pipeline import run_pipeline

    await run_pipeline(meeting_id)
    assert meeting_id in calls


@pytest.mark.asyncio
async def test_pipeline_hook_is_noop_when_disabled(
    client, monkeypatch
):
    """With ``ENABLE_EMBEDDINGS_PIPELINE=false``, the pipeline does
    NOT call ``_run_embeddings_after_summary``."""
    from app.config import get_settings

    meeting_id = await _create_ready_meeting_with_summary(
        client, title="Disabled"
    )

    settings = get_settings()
    original = settings.enable_embeddings_pipeline
    settings.enable_embeddings_pipeline = False
    try:
        calls: list[str] = []

        async def _spy(mid: str) -> None:
            calls.append(mid)
            return None

        monkeypatch.setattr(
            "app.pipeline._run_embeddings_after_summary", _spy
        )

        async def _noop_inner(*args, **kwargs):
            return None

        async def _noop_summary(mid: str) -> None:
            return None

        monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
        monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)

        factory = get_session_factory()
        async with factory() as session:
            meeting = (
                await session.execute(
                    select(Meeting).where(Meeting.id == meeting_id)
                )
            ).scalar_one()
            meeting.status = MeetingStatus.UPLOADED
            await session.commit()

        from app.pipeline import run_pipeline

        await run_pipeline(meeting_id)
        assert calls == []
    finally:
        settings.enable_embeddings_pipeline = original
