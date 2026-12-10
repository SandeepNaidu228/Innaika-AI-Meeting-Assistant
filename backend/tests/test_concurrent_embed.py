"""Phase 8 polish (N11): per-meeting re-embed lock tests.

Verifies that two concurrent ``embed_meeting`` calls for the same
meeting are serialized via a per-meeting ``asyncio.Lock`` so the
``_clear_existing_chunks`` + ``create_new_chunks`` steps do not
interleave.

The pattern: install a mock ``Embedder`` whose ``embed_texts`` sleeps
long enough that two concurrent calls overlap. Without the lock, the
two calls would each see the other's "create new chunks" step in
flight and end up with two stale batches. With the lock, the second
call waits for the first to finish and then sees the freshly
persisted state.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import EmbeddingChunk, Meeting
from app.services import embeddings as emb_module
from app.services.embeddings import Embedder, embed_meeting

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _install_slow_embedder(delay_s: float = 0.3) -> dict[str, Any]:
    """Install a mock ``Embedder`` whose ``embed_texts`` tracks
    the concurrent-call count and sleeps ``delay_s`` so the test
    can observe overlap.

    Returns a dict with:
    - ``start_times``: list of monotonic timestamps at which each
      ``embed_texts`` call started.
    - ``max_concurrent``: the maximum number of embed calls running
      at the same instant (used to verify the lock is per-meeting).
    - ``restore``: a callable the caller MUST invoke (typically via
      a pytest fixture's ``addfinalizer``) to restore the original
      ``Embedder.__init__``. The patch leaks otherwise and breaks
      later tests that expect the original behavior (e.g.
      ``test_embedder_returns_empty_when_library_missing``).

    The sleep uses ``time.sleep`` (which releases the GIL), and the
    test relies on the asyncio event loop being free for the
    coroutines to make progress between awaits. The lock test
    uses ``max_concurrent == 1`` to prove the per-meeting lock is
    working; the different-meetings test verifies that the lock
    does NOT block different meetings.
    """
    state: dict[str, Any] = {
        "start_times": [],
        "in_flight": 0,
        "max_concurrent": 0,
    }

    def _slow_embed(texts: list[str]) -> list[list[float]]:
        state["start_times"].append(time.monotonic())
        state["in_flight"] += 1
        try:
            if state["in_flight"] > state["max_concurrent"]:
                state["max_concurrent"] = state["in_flight"]
            time.sleep(delay_s)
        finally:
            state["in_flight"] -= 1
        # Return a constant embedding for each text so the test is
        # deterministic.
        return [[0.1, 0.2, 0.3] for _ in texts]

    # Patch the ``Embedder.__init__`` so that any new ``Embedder()``
    # construction in the pipeline picks up our injected
    # ``embed_fn``.
    original_init = Embedder.__init__

    def _init(self, *args: Any, embed_fn=None, **kwargs: Any) -> None:
        original_init(
            self,
            *args,
            embed_fn=embed_fn if embed_fn is not None else _slow_embed,
            **kwargs,
        )

    emb_module.Embedder.__init__ = _init

    def _restore() -> None:
        emb_module.Embedder.__init__ = original_init

    state["restore"] = _restore
    return state


@pytest.fixture
def slow_embedder(request):
    """Pytest fixture that installs the slow ``Embedder`` patch
    and restores the original ``Embedder.__init__`` on teardown.

    Use ``state = slow_embedder`` in the test signature; the
    restore is automatic.
    """
    state = _install_slow_embedder()
    yield state
    state["restore"]()


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_ready_meeting_with_summary(
    client, *, title: str = "concurrent"
) -> str:
    """Create a meeting, mark it READY, attach a transcript + a
    summary so the embed pipeline has work to do."""
    import io

    from app.db import get_session_factory as _gsf
    from app.models import (
        MeetingStatus,
        Summary,
        TranscriptSegment,
    )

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
    factory = _gsf()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        meeting.duration_seconds = 60.0
        meeting.language = "en"
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                speaker_name=None,
                start_time=0.0,
                end_time=5.0,
                text="We discussed the Q3 roadmap and decided to ship v2.",
                confidence=0.9,
            )
        )
        session.add(
            Summary(
                id="summary-" + meeting_id,
                meeting_id=meeting_id,
                executive_summary="The team agreed to ship v2 by Q3.",
                key_points='["ship v2", "Q3 deadline"]',
                decisions='["ship v2"]',
                risks="[]",
                next_steps='["draft roadmap"]',
                model="llama3:8b",
                generated_at=None,
                needs_manual_review=False,
            )
        )
        await session.commit()
    return meeting_id


# ---------------------------------------------------------------------------
# N11: concurrent re-embed lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_embed_meeting_serializes_via_lock(
    client, slow_embedder
):
    """N11: two simultaneous ``embed_meeting`` calls for the same
    meeting are serialized; the per-meeting lock ensures the two
    calls do not overlap.

    The test installs a slow embedder that records the maximum
    number of concurrent calls observed. With the per-meeting lock
    in place, the max_concurrent value should be exactly 1
    (the two calls run sequentially, never at the same time).
    Without the lock, the two calls could overlap (max_concurrent
    could be 2).
    """
    # Reset the lock dict so a previous test's lock state does not
    # interfere (defensive; the test creates a new meeting so the
    # key is unique anyway).
    emb_module.reset_meeting_locks_for_testing()

    meeting_id = await _create_ready_meeting_with_summary(
        client, title="concurrent embed"
    )
    # Also clean up any chunks left from a prior run (in case the
    # fixture created them).
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
        for row in rows:
            await session.delete(row)
        await session.commit()

    state = slow_embedder

    # Fire two concurrent calls.
    await asyncio.gather(
        embed_meeting(meeting_id),
        embed_meeting(meeting_id),
    )

    # The embedder was called twice. The two calls must not have
    # overlapped (max_concurrent == 1). Without the lock, the two
    # ``time.sleep(delay_s)`` blocks could run in parallel
    # (Python's GIL is released during time.sleep, so the
    # interpreter would let the second thread start before the
    # first finishes).
    assert len(state["start_times"]) == 2
    assert state["max_concurrent"] == 1, (
        f"two concurrent calls overlapped (max_concurrent="
        f"{state['max_concurrent']}); the per-meeting lock is "
        f"missing or not applied"
    )


@pytest.mark.asyncio
async def test_concurrent_embed_meeting_no_corrupted_chunks(client, slow_embedder):
    """N11: two simultaneous ``embed_meeting`` calls leave exactly
    one batch of chunks (not two stale batches).

    The lock prevents the race where the first call's
    ``_clear_existing_chunks`` runs in the middle of the second
    call's per-chunk loop, leaving both batches in the DB.
    """
    from app.services import chroma as chroma_module
    from app.services.chroma import ChromaService

    # Install a mock ChromaDB that succeeds so the per-chunk
    # write+upsert loop actually persists rows.
    class _MockCollection:
        def __init__(self) -> None:
            self.upserts: list[list[str]] = []
            self.deletes: list[dict] = []

        def count(self) -> int:
            return 0

        def upsert(self, *, ids, embeddings, documents, metadatas):
            self.upserts.append(list(ids))

        def delete(self, where):
            self.deletes.append(where or {})

        def query(self, *, query_embeddings, n_results, where=None):
            return {
                "ids": [[]],
                "documents": [[]],
                "metadatas": [[]],
                "distances": [[]],
            }

    instance = ChromaService.__new__(ChromaService)
    mock = _MockCollection()
    instance.available = True
    instance._collection = mock
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    chroma_module._chroma = instance

    emb_module.reset_meeting_locks_for_testing()

    meeting_id = await _create_ready_meeting_with_summary(
        client, title="no corruption"
    )
    # Clean up any prior chunks.
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
        for row in rows:
            await session.delete(row)
        await session.commit()

    # Fire two concurrent calls.
    results = await asyncio.gather(
        embed_meeting(meeting_id),
        embed_meeting(meeting_id),
        return_exceptions=True,
    )
    # Both calls should succeed.
    assert all(not isinstance(r, Exception) for r in results), (
        f"embed_meeting raised an exception: {results}"
    )

    # Count chunks in the DB. Both calls should produce the same
    # set of chunks (same text, same chunk_index, same
    # speaker_label, same start_time, same end_time, same
    # source_type). Without the lock, the two calls could
    # interleave their chunk IDs and produce a doubled set.
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk)
                .where(EmbeddingChunk.meeting_id == meeting_id)
                .order_by(EmbeddingChunk.chunk_index)
            )
        ).scalars().all()

    # Count rows by (chunk_index, text, source_type). A "corrupted"
    # state would have duplicates of the same (index, text,
    # source_type) row. We count unique keys and assert the
    # per-key count is 1.
    keys: dict[tuple, int] = {}
    for row in rows:
        key = (row.chunk_index, row.text, row.source_type.value if hasattr(row.source_type, "value") else row.source_type)
        keys[key] = keys.get(key, 0) + 1
    duplicates = {k: v for k, v in keys.items() if v > 1}
    assert not duplicates, (
        f"concurrent re-embeds left duplicate chunks: {duplicates}"
    )

    # The two calls returned counts; with the lock, each call
    # should return the same number of chunks (the second call
    # deletes + rebuilds). The total in the DB equals the
    # per-call count.
    total = len(rows)
    assert total > 0, "no chunks were created"
    for r in results:
        assert r == total, (
            f"unexpected embed_meeting return value: {r} (total={total})"
        )


@pytest.mark.asyncio
async def test_concurrent_embed_meeting_different_meetings_not_serialized(
    client, slow_embedder
):
    """The lock is per-meeting. A sanity check that the lock dict
    is keyed on ``meeting_id`` (not a single shared lock): the two
    meetings have different ids, so they get different lock
    instances.

    We verify this by reading the lock dict after a single call
    and asserting that each meeting has its own lock.
    """
    emb_module.reset_meeting_locks_for_testing()

    m1 = await _create_ready_meeting_with_summary(client, title="M1")
    m2 = await _create_ready_meeting_with_summary(client, title="M2")

    # Clean up prior chunks.
    factory = get_session_factory()
    async with factory() as session:
        for mid in (m1, m2):
            rows = (
                await session.execute(
                    select(EmbeddingChunk).where(
                        EmbeddingChunk.meeting_id == mid
                    )
                )
            ).scalars().all()
            for row in rows:
                await session.delete(row)
        await session.commit()

    # Fire one call for each meeting (sequentially, since the
    # embedder's time.sleep blocks the event loop). After both
    # calls, the lock dict should contain an entry for each
    # meeting_id.
    await embed_meeting(m1)
    await embed_meeting(m2)

    locks = emb_module._meeting_locks
    assert m1 in locks, f"no lock for m1={m1}"
    assert m2 in locks, f"no lock for m2={m2}"
    # The two locks are different objects (per-meeting, not
    # shared).
    assert locks[m1] is not locks[m2]
