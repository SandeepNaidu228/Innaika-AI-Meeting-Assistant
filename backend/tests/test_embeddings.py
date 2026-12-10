"""FR-21: Embedding pipeline tests (Phase 7).

Coverage:
- :func:`chunk_transcript` groups consecutive same-speaker segments.
- :func:`chunk_transcript` splits a single over-long segment on
  sentence boundaries.
- :func:`build_summary_chunks` produces 1 SUMMARY + N DECISION + N
  ACTION_ITEM chunks.
- :class:`Embedder.embed_texts` with a mocked encoder returns lists
  of floats.
- :class:`Embedder.embed_texts` when ``sentence-transformers`` is
  missing → returns empty list.
- :func:`embed_meeting` happy path: chunks created + persisted +
  ChromaDB upsert called.
- :func:`embed_meeting` with ``EmbeddingUnavailable`` → no chunks
  created, ``JobRun(EMBED, FAILED)``.
- :func:`embed_meeting` per-chunk failure: 5 chunks, 2nd fails →
  4 chunks in DB (1st, 3rd, 4th, 5th).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    EmbeddingChunk,
    EmbeddingSourceType,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    Summary,
    TranscriptSegment,
)
from app.services.chroma import ChromaService
from app.services.embeddings import (
    Embedder,
    EmbeddingUnavailable,
    build_summary_chunks,
    chunk_transcript,
    embed_meeting,
    index_drifted,
    is_backchannel,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seg(
    meeting_id: str,
    *,
    text: str,
    speaker: str = "SPEAKER_00",
    start: float = 0.0,
    end: float = 1.0,
) -> TranscriptSegment:
    return TranscriptSegment(
        meeting_id=meeting_id,
        speaker_label=speaker,
        speaker_name=None,
        start_time=start,
        end_time=end,
        text=text,
    )


def _fake_embed_fn_factory(dim: int = 4) -> Any:
    """Build a fake encode function that returns unit vectors."""

    def _encode(texts: list[str]) -> list[list[float]]:
        return [[0.1] * dim for _ in texts]

    return _encode


def _mock_chroma() -> ChromaService:
    """Return a ChromaService instance that has ``available=True`` and
    records upserts + deletes in module-level lists.

    This bypasses the real ``chromadb`` import (which is not
    installed in the test env) and lets the tests assert the
    per-chunk persistence contract.
    """
    state = {
        "upserts": [],
        "deletes": [],
    }

    class _MockCollection:
        def count(self) -> int:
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

    instance = ChromaService.__new__(ChromaService)
    instance.available = True
    instance._collection = _MockCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    instance._state = state  # type: ignore[attr-defined]
    return instance


# ---------------------------------------------------------------------------
# chunk_transcript
# ---------------------------------------------------------------------------


def test_chunk_transcript_groups_consecutive_same_speaker_segments():
    """Consecutive same-speaker segments are merged into one chunk."""
    meeting_id = "m1"
    segments = [
        _seg(meeting_id, text="Hello.", speaker="A", start=0.0, end=1.0),
        _seg(meeting_id, text="How are you?", speaker="A", start=1.0, end=2.0),
        _seg(meeting_id, text="Fine, thanks.", speaker="B", start=2.0, end=3.0),
        _seg(meeting_id, text="Good.", speaker="A", start=3.0, end=4.0),
    ]
    chunks = chunk_transcript(segments)
    # 3 chunks: [A0+A1], [B], [A3]
    assert len(chunks) == 3
    assert chunks[0]["speaker_label"] == "A"
    assert "Hello." in chunks[0]["text"]
    assert "How are you?" in chunks[0]["text"]
    assert chunks[0]["source_type"] == EmbeddingSourceType.TRANSCRIPT
    assert chunks[1]["speaker_label"] == "B"
    assert chunks[1]["text"] == "Fine, thanks."
    assert chunks[2]["speaker_label"] == "A"
    assert chunks[2]["text"] == "Good."


def test_chunk_transcript_splits_overlong_segment_on_sentence_boundaries():
    """A single over-long segment is split on sentence boundaries.

    The spec calls for ``re.split(r'(?<=[.!?])\\s+', text)``, so the
    test text must contain a period / question mark / exclamation
    mark immediately followed by whitespace. We use a pattern of
    ``"Sentence one. Sentence two. "`` repeated 200 times.
    """
    meeting_id = "m1"
    sentence = "Sentence one. Sentence two. "
    long_text = (sentence * 200).strip()  # ~4800 chars
    segments = [
        _seg(meeting_id, text=long_text, speaker="A", start=0.0, end=60.0),
    ]
    chunks = chunk_transcript(segments)
    # The single segment is over the budget, so it splits.
    assert len(chunks) > 1
    # All chunks share the same speaker + time range.
    for chunk in chunks:
        assert chunk["speaker_label"] == "A"
        assert chunk["start_time"] == 0.0
        assert chunk["end_time"] == 60.0
        assert chunk["source_type"] == EmbeddingSourceType.TRANSCRIPT


def test_chunk_transcript_empty_input_returns_empty_list():
    assert chunk_transcript([]) == []


def test_chunk_transcript_skips_backchannel_segments():
    """Pure acknowledgment / filler segments ("yeah", "okay",
    "so it looks like") are dropped so they never become
    low-information index chunks."""
    meeting_id = "m1"
    segments = [
        _seg(meeting_id, text="So it looks like.", speaker="A", start=0.0, end=1.0),
        _seg(meeting_id, text="We should ship the API by Friday.", speaker="A", start=1.0, end=3.0),
        _seg(meeting_id, text="Yeah.", speaker="B", start=3.0, end=4.0),
        _seg(meeting_id, text="Cool, cool.", speaker="A", start=4.0, end=5.0),
        _seg(meeting_id, text="And the docs need an owner.", speaker="B", start=5.0, end=7.0),
    ]
    chunks = chunk_transcript(segments)
    # Only the two informative segments survive, merged into two
    # chunks (A and B are different speakers).
    assert len(chunks) == 2
    texts = [c["text"] for c in chunks]
    assert "API by Friday" in texts[0]
    assert "docs need an owner" in texts[1]
    assert all("yeah" not in t.lower() for t in texts)


def test_is_backchannel_true_for_filler_and_false_for_content():
    assert is_backchannel("so it looks like")
    assert is_backchannel("Yeah.")
    assert is_backchannel("Cool, cool.")
    assert is_backchannel("okay okay")
    assert not is_backchannel("We should ship the API by Friday.")
    assert not is_backchannel("John, is the login API ready?")


def test_chunk_transcript_records_start_and_end_times():
    meeting_id = "m1"
    segments = [
        _seg(meeting_id, text="A", speaker="A", start=5.0, end=6.0),
        _seg(meeting_id, text="B", speaker="A", start=6.0, end=8.0),
    ]
    chunks = chunk_transcript(segments)
    assert len(chunks) == 1
    assert chunks[0]["start_time"] == 5.0
    assert chunks[0]["end_time"] == 8.0


# ---------------------------------------------------------------------------
# build_summary_chunks
# ---------------------------------------------------------------------------


def _summary(
    *,
    executive: str | None = "exec",
    decisions: list[str] | None = None,
    next_steps: list[str] | None = None,
) -> Summary:
    return Summary(
        id="sum1",
        meeting_id="m1",
        executive_summary=executive,
        key_points=None,
        decisions=json.dumps(decisions or []),
        risks=None,
        next_steps=json.dumps(next_steps or []),
        model=None,
        generated_at=None,
        needs_manual_review=None,
    )


def test_build_summary_chunks_no_summary_returns_empty():
    assert build_summary_chunks(None) == []


def test_build_summary_chunks_one_summary_and_decisions_and_action_items():
    summary = _summary(
        executive="The team agreed to ship v2 by end of Q3.",
        decisions=["Adopt v2 spec", "Reassign Alice to API"],
        next_steps=["Draft RFC by Friday", "Schedule design review"],
    )
    chunks = build_summary_chunks(summary)
    # 1 SUMMARY + 2 DECISION + 2 ACTION_ITEM = 5
    assert len(chunks) == 5
    by_type: dict[EmbeddingSourceType, list[dict]] = {}
    for c in chunks:
        by_type.setdefault(c["source_type"], []).append(c)
    assert len(by_type[EmbeddingSourceType.SUMMARY]) == 1
    assert by_type[EmbeddingSourceType.SUMMARY][0]["text"].startswith("The team agreed")
    assert len(by_type[EmbeddingSourceType.DECISION]) == 2
    assert "Adopt v2 spec" in {c["text"] for c in by_type[EmbeddingSourceType.DECISION]}
    assert len(by_type[EmbeddingSourceType.ACTION_ITEM]) == 2
    assert "Draft RFC by Friday" in {c["text"] for c in by_type[EmbeddingSourceType.ACTION_ITEM]}


# ---------------------------------------------------------------------------
# Embedder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embedder_with_injected_encoder_returns_floats():
    """The injected ``embed_fn`` is used; output is one vector per text."""
    enc = Embedder(embed_fn=_fake_embed_fn_factory(dim=384))
    vectors = await enc.embed_texts(["hello", "world"])
    assert len(vectors) == 2
    assert all(len(v) == 384 for v in vectors)
    assert all(isinstance(x, float) for v in vectors for x in v)


@pytest.mark.asyncio
async def test_embedder_returns_empty_for_empty_input():
    enc = Embedder(embed_fn=_fake_embed_fn_factory())
    assert await enc.embed_texts([]) == []


def test_embedder_returns_empty_when_library_missing(monkeypatch):
    """When ``sentence-transformers`` is not importable, the Embedder
    returns an empty list (the "graceful skip" path)."""
    import builtins
    import sys

    # Remove the cached module so the import inside the Embedder
    # actually fails.
    sys.modules.pop("sentence_transformers", None)

    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "sentence_transformers" or name.startswith(
            "sentence_transformers"
        ):
            raise ImportError("simulated: sentence-transformers not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)

    # Construct a new Embedder instance. The import is lazy, so
    # ``_ensure_loaded`` will hit our ``__import__`` override when
    # ``embed_texts`` is called.
    enc = Embedder()  # No injected fn; will hit the import.
    import asyncio

    async def _run():
        return await enc.embed_texts(["hi"])

    result = asyncio.run(_run())
    assert result == []
    # monkeypatch.undo() is called by pytest automatically.


# ---------------------------------------------------------------------------
# embed_meeting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embed_meeting_happy_path_creates_chunks_and_calls_chroma(
    client, monkeypatch
):
    """Happy path: chunks are persisted + ChromaDB is upserted."""
    # Seed a meeting + segments + summary.
    import uuid
    from datetime import datetime

    from app.models import MeetingSource, MeetingStatus

    factory = get_session_factory()
    meeting_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(
            Meeting(
                id=meeting_id,
                title="Embed happy",
                status=MeetingStatus.READY,
                source=MeetingSource.UPLOAD,
                storage_path="recordings/x.wav",
                language="en",
                duration_seconds=60.0,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        session.add_all(
            [
                _seg(
                    meeting_id,
                    text="Alice will draft the spec.",
                    speaker="A",
                    start=0.0,
                    end=2.0,
                ),
                _seg(
                    meeting_id,
                    text="Bob will review.",
                    speaker="B",
                    start=2.0,
                    end=3.0,
                ),
            ]
        )
        session.add(
            Summary(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                executive_summary="Ship v2.",
                key_points=None,
                decisions=json.dumps(["Adopt v2 spec"]),
                risks=None,
                next_steps=json.dumps(["Draft RFC"]),
                model="llama3",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        await session.commit()

    # Mock the ChromaDB singleton used by the embeddings service.
    mock = _mock_chroma()
    monkeypatch.setattr(
        "app.services.embeddings.get_chroma", lambda: mock
    )

    # Inject a fake encoder.
    enc = Embedder(embed_fn=_fake_embed_fn_factory())
    created = await embed_meeting(meeting_id, embedder=enc)
    # 2 transcript chunks (A, B) + 1 SUMMARY + 1 DECISION + 1 ACTION_ITEM
    # = 5 chunks.
    assert created == 5

    # Verify DB rows.
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    assert len(rows) == 5
    by_type: dict[str, int] = {}
    for row in rows:
        by_type[row.source_type.value] = by_type.get(row.source_type.value, 0) + 1
    assert by_type["TRANSCRIPT"] == 2
    assert by_type["SUMMARY"] == 1
    assert by_type["DECISION"] == 1
    assert by_type["ACTION_ITEM"] == 1

    # Verify ChromaDB was called.
    upserts = mock._state["upserts"]  # type: ignore[attr-defined]
    assert len(upserts) == 5
    # Metadata includes the spec-required keys.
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
                assert key in meta, f"missing metadata key: {key}"

    # A SUCCESS JobRun(EMBED) was written.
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


@pytest.mark.asyncio
async def test_embed_meeting_handles_embedding_unavailable_with_failed_job_run(
    client, monkeypatch
):
    """When the encoder raises EmbeddingUnavailable, no chunks are
    created and a FAILED JobRun is recorded with the SKIPPED note."""

    import uuid
    from datetime import datetime

    from app.models import MeetingSource, MeetingStatus

    factory = get_session_factory()
    meeting_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(
            Meeting(
                id=meeting_id,
                title="Embed fail",
                status=MeetingStatus.READY,
                source=MeetingSource.UPLOAD,
                storage_path="recordings/x.wav",
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        session.add(
            _seg(
                meeting_id,
                text="Alice will draft the spec.",
                speaker="A",
                start=0.0,
                end=2.0,
            )
        )
        await session.commit()

    # Encoder that raises EmbeddingUnavailable.
    def _raise(texts):
        raise EmbeddingUnavailable("simulated model download failure")

    enc = Embedder(embed_fn=_raise)
    with pytest.raises(EmbeddingUnavailable):
        await embed_meeting(meeting_id, embedder=enc)

    # No chunks persisted.
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    assert len(rows) == 0

    # A FAILED JobRun with the SKIPPED note was written.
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
    assert runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (runs[0].error_message or "")
    assert "simulated model download failure" in (runs[0].error_message or "")


@pytest.mark.asyncio
async def test_embed_meeting_isolates_per_chunk_failure(
    client, monkeypatch
):
    """5 chunks, 2nd one fails. 4 chunks should be in the DB.

    We use a different speaker per segment so each segment becomes
    its own chunk (parity with how alternating speakers would be
    chunked in production).
    """

    import uuid
    from datetime import datetime

    from app.models import MeetingSource, MeetingStatus

    factory = get_session_factory()
    meeting_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(
            Meeting(
                id=meeting_id,
                title="Embed partial",
                status=MeetingStatus.READY,
                source=MeetingSource.UPLOAD,
                storage_path="recordings/x.wav",
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        # 5 segments with alternating speakers → 5 transcript chunks.
        for i in range(5):
            session.add(
                _seg(
                    meeting_id,
                    text=f"segment {i}",
                    speaker=f"SPEAKER_{i:02d}",
                    start=float(i),
                    end=float(i + 1),
                )
            )
        await session.commit()

    # Mock chroma so the 2nd chunk's upsert raises. The service
    # calls ``upsert`` once per chunk (single-element list), so we
    # count failures across calls.
    state = {"upserts": [], "calls": 0}

    class _MockCollection:
        def count(self):
            return 0

        def upsert(self, *, ids, embeddings, documents, metadatas):
            call_id = state["calls"]
            state["calls"] += 1
            if call_id == 1:  # 0-indexed: 2nd call fails
                raise RuntimeError("chroma down on chunk 2")
            state["upserts"].append(
                {
                    "ids": ids,
                    "embeddings": embeddings,
                    "documents": documents,
                    "metadatas": metadatas,
                }
            )

        def delete(self, where):
            return None

    instance = ChromaService.__new__(ChromaService)
    instance.available = True
    instance._collection = _MockCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    instance._state = state  # type: ignore[attr-defined]
    monkeypatch.setattr(
        "app.services.embeddings.get_chroma", lambda: instance
    )

    enc = Embedder(embed_fn=_fake_embed_fn_factory())
    created = await embed_meeting(meeting_id, embedder=enc)
    # 1st, 3rd, 4th, 5th succeeded (2nd failed) → 4 created.
    assert created == 4

    # DB has 4 rows.
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    assert len(rows) == 4
    # The "segment 1" chunk is missing.
    texts = {r.text for r in rows}
    assert "segment 0" in texts
    assert "segment 1" not in texts
    assert "segment 4" in texts


@pytest.mark.asyncio
async def test_embed_meeting_returns_zero_for_unknown_meeting(client):
    """An unknown meeting_id returns 0 and does not crash."""
    enc = Embedder(embed_fn=_fake_embed_fn_factory())
    assert await embed_meeting("does-not-exist", embedder=enc) == 0


# ---------------------------------------------------------------------------
# index_drifted (startup index-integrity check)
# ---------------------------------------------------------------------------


def _mock_chroma_with_count(count: int) -> ChromaService:
    """Return a ChromaService whose collection reports a fixed count."""

    class _MockCollection:
        def count(self) -> int:
            return count

    instance = ChromaService.__new__(ChromaService)
    instance.available = True
    instance._collection = _MockCollection()
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    return instance


async def _seed_meeting(
    meeting_id: str,
    *,
    status: str,
    with_segments: bool = True,
) -> None:
    """Insert a meeting (optionally with transcript segments)."""
    from datetime import datetime

    from app.models import MeetingSource, MeetingStatus

    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Meeting(
                id=meeting_id,
                title=f"Drift test {meeting_id}",
                status=MeetingStatus(status),
                source=MeetingSource.UPLOAD,
                storage_path="recordings/x.wav",
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        if with_segments:
            session.add(
                _seg(
                    meeting_id,
                    text="This meeting actually has transcript content.",
                    speaker="A",
                    start=0.0,
                    end=2.0,
                )
            )
        await session.commit()


@pytest.mark.asyncio
async def test_index_drifted_false_when_counts_match(client, monkeypatch):
    """Chroma count == READY chunk rows → no drift."""
    meeting_id = "drift-synced"
    await _seed_meeting(meeting_id, status="READY")

    # Create one EmbeddingChunk row for the READY meeting.
    import uuid
    from datetime import datetime

    factory = get_session_factory()
    async with factory() as session:
        session.add(
            EmbeddingChunk(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                chunk_index=0,
                text="chunk",
                vector_id="v1",
                source_type=EmbeddingSourceType.TRANSCRIPT,
                speaker_label="A",
                start_time=0.0,
                end_time=2.0,
                created_at=datetime.utcnow(),
            )
        )
        await session.commit()

    monkeypatch.setattr(
        "app.services.embeddings.get_chroma",
        lambda: _mock_chroma_with_count(1),
    )
    assert await index_drifted() is False


@pytest.mark.asyncio
async def test_index_drifted_true_when_chroma_mostly_empty(client, monkeypatch):
    """Chroma far below DB rows for READY meetings → drift."""
    meeting_id = "drift-half"
    await _seed_meeting(meeting_id, status="READY")

    # 10 chunk rows for the READY meeting, Chroma holds only 1.
    import uuid
    from datetime import datetime

    factory = get_session_factory()
    async with factory() as session:
        for i in range(10):
            session.add(
                EmbeddingChunk(
                    id=str(uuid.uuid4()),
                    meeting_id=meeting_id,
                    chunk_index=i,
                    text=f"chunk {i}",
                    vector_id=f"v{i}",
                    source_type=EmbeddingSourceType.TRANSCRIPT,
                    speaker_label="A",
                    start_time=0.0,
                    end_time=2.0,
                    created_at=datetime.utcnow(),
                )
            )
        await session.commit()

    monkeypatch.setattr(
        "app.services.embeddings.get_chroma",
        lambda: _mock_chroma_with_count(1),
    )
    assert await index_drifted() is True


@pytest.mark.asyncio
async def test_index_drifted_ignores_non_ready_meeting_rows(client, monkeypatch):
    """Chunks from FAILED meetings do not keep the drift check true.

    ``reindex_ready_meetings`` only rebuilds READY meetings, so a
    FAILED meeting's leftover rows must not make ``index_drifted``
    return True forever (which would reindex on every startup).
    """
    await _seed_meeting("drift-failed", status="FAILED")

    # A FAILED meeting holds 10 chunk rows, but Chroma holds 0.
    import uuid
    from datetime import datetime

    factory = get_session_factory()
    async with factory() as session:
        for i in range(10):
            session.add(
                EmbeddingChunk(
                    id=str(uuid.uuid4()),
                    meeting_id="drift-failed",
                    chunk_index=i,
                    text=f"chunk {i}",
                    vector_id=f"v{i}",
                    source_type=EmbeddingSourceType.TRANSCRIPT,
                    speaker_label="A",
                    start_time=0.0,
                    end_time=2.0,
                    created_at=datetime.utcnow(),
                )
            )
        await session.commit()

    monkeypatch.setattr(
        "app.services.embeddings.get_chroma",
        lambda: _mock_chroma_with_count(0),
    )
    # No READY meeting has chunks, and the only READY-less rows are
    # from a FAILED meeting → not drifted.
    assert await index_drifted() is False


@pytest.mark.asyncio
async def test_index_drifted_true_when_ready_meeting_never_indexed(
    client, monkeypatch
):
    """Chroma empty + no chunk rows, but a READY meeting with
    transcript content exists → drift (it was never indexed)."""
    await _seed_meeting("drift-never", status="READY")

    monkeypatch.setattr(
        "app.services.embeddings.get_chroma",
        lambda: _mock_chroma_with_count(0),
    )
    assert await index_drifted() is True


@pytest.mark.asyncio
async def test_index_drifted_false_for_contentless_ready_meeting(
    client, monkeypatch
):
    """Chroma empty + no rows, READY meeting with NO transcript
    content → not drifted (nothing to index, so no permanent
    reindex on every startup)."""
    await _seed_meeting("drift-empty", status="READY", with_segments=False)

    monkeypatch.setattr(
        "app.services.embeddings.get_chroma",
        lambda: _mock_chroma_with_count(0),
    )
    assert await index_drifted() is False
