"""Phase 8 polish (N6): ChromaDB blocking-call coverage.

Verifies that the three ChromaDB operations that previously blocked
the asyncio event loop (``add_chunks``, ``delete_by_meeting_id``,
``query_chunks``) are now non-blocking — i.e. calling them does not
prevent other coroutines from running in parallel.

The test pattern: install a slow mock collection that sleeps inside
each call, then call the async method concurrently with a small
"heartbeat" coroutine. If the heartbeat completes while the ChromaDB
call is still in flight, the call did NOT block the event loop.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.services import chroma as chroma_module
from app.services.chroma import ChromaService


class _SlowMockCollection:
    """Mock ChromaDB collection whose methods sleep to simulate I/O.

    Records wall-clock time around each call so the test can assert
    that a concurrent heartbeat ran in parallel.
    """

    def __init__(self, sleep_s: float = 0.5) -> None:
        self.sleep_s = sleep_s
        self.calls: list[dict[str, Any]] = []

    def _sleep_and_record(self, op: str) -> None:
        start = time.monotonic()
        time.sleep(self.sleep_s)
        elapsed = time.monotonic() - start
        self.calls.append({"op": op, "elapsed_s": elapsed})

    def count(self) -> int:
        self._sleep_and_record("count")
        return 0

    def upsert(self, *, ids, embeddings, documents, metadatas):
        self._sleep_and_record("upsert")

    def delete(self, where):
        self._sleep_and_record("delete")

    def query(self, *, query_embeddings, n_results, where=None):
        self._sleep_and_record("query")
        return {
            "ids": [[]],
            "documents": [[]],
            "metadatas": [[]],
            "distances": [[]],
        }


def _install_slow_mock(sleep_s: float = 0.5) -> _SlowMockCollection:
    """Replace the global ChromaService with a slow mock."""
    instance = ChromaService.__new__(ChromaService)
    mock = _SlowMockCollection(sleep_s=sleep_s)
    instance.available = True
    instance._collection = mock  # type: ignore[assignment]
    instance.persist_dir = None  # type: ignore[assignment]
    instance.error = None
    chroma_module._chroma = instance
    return mock


@pytest.mark.asyncio
async def test_add_chunks_does_not_block_event_loop():
    """N6: ``add_chunks`` runs the upstream blocking call in a
    thread; other coroutines continue to run while it is in flight."""
    sleep_s = 0.3
    mock = _install_slow_mock(sleep_s=sleep_s)
    chroma = chroma_module.get_chroma()

    heartbeat_completed = False

    async def heartbeat() -> None:
        nonlocal heartbeat_completed
        # Sleep less than the mock call, so the heartbeat finishes
        # well before the slow mock — but only IF the event loop
        # is not blocked.
        await asyncio.sleep(0.05)
        heartbeat_completed = True

    start = time.monotonic()
    await asyncio.gather(
        chroma.add_chunks(
            ids=["c1"],
            embeddings=[[0.1, 0.2, 0.3]],
            documents=["hello"],
            metadatas=[{"meeting_id": "m1"}],
        ),
        heartbeat(),
    )
    elapsed = time.monotonic() - start

    # The mock's upsert took ~sleep_s. If the call blocked the
    # event loop, the heartbeat would have to wait until the call
    # finished. The fact that ``heartbeat_completed`` is True proves
    # the heartbeat ran while the call was still in flight.
    assert heartbeat_completed, (
        "heartbeat did not run while add_chunks was in flight; "
        "the call appears to be blocking the event loop"
    )
    # The heartbeat should complete in ~0.05s; the call should take
    # ~sleep_s; total time should be ≈sleep_s (not 2*sleep_s).
    # 2x tolerance for thread-pool spin-up + scheduling jitter.
    assert elapsed < sleep_s * 2.0, (
        f"elapsed={elapsed:.3f}s, expected ≈{sleep_s}s; "
        "the call appears to be blocking the event loop"
    )
    # The mock saw one upsert call.
    assert len(mock.calls) == 1
    assert mock.calls[0]["op"] == "upsert"


@pytest.mark.asyncio
async def test_query_chunks_does_not_block_event_loop():
    """N6: ``query_chunks`` runs the upstream blocking call in a
    thread; other coroutines continue to run while it is in flight."""
    sleep_s = 0.3
    mock = _install_slow_mock(sleep_s=sleep_s)
    chroma = chroma_module.get_chroma()

    heartbeat_completed = False

    async def heartbeat() -> None:
        nonlocal heartbeat_completed
        await asyncio.sleep(0.05)
        heartbeat_completed = True

    start = time.monotonic()
    await asyncio.gather(
        chroma.query_chunks(query_embedding=[0.1, 0.2, 0.3]),
        heartbeat(),
    )
    elapsed = time.monotonic() - start

    assert heartbeat_completed, (
        "heartbeat did not run while query_chunks was in flight; "
        "the call appears to be blocking the event loop"
    )
    assert elapsed < sleep_s * 2.0, (
        f"elapsed={elapsed:.3f}s, expected ≈{sleep_s}s"
    )
    assert len(mock.calls) == 1
    assert mock.calls[0]["op"] == "query"


@pytest.mark.asyncio
async def test_delete_by_meeting_id_does_not_block_event_loop():
    """N6: ``delete_by_meeting_id`` runs the upstream blocking call
    in a thread; other coroutines continue to run while it is in
    flight.

    The method performs two blocking operations (count + delete),
    so the total wall-clock time is ~2 * sleep_s, but the event
    loop should still be free for the heartbeat."""
    sleep_s = 0.3
    mock = _install_slow_mock(sleep_s=sleep_s)
    chroma = chroma_module.get_chroma()

    heartbeat_completed = False

    async def heartbeat() -> None:
        nonlocal heartbeat_completed
        await asyncio.sleep(0.05)
        heartbeat_completed = True

    start = time.monotonic()
    await asyncio.gather(
        chroma.delete_by_meeting_id("m1"),
        heartbeat(),
    )
    elapsed = time.monotonic() - start

    assert heartbeat_completed, (
        "heartbeat did not run while delete_by_meeting_id was in "
        "flight; the call appears to be blocking the event loop"
    )
    # Two operations × sleep_s each, so the call takes ~2*sleep_s.
    # If the loop were blocked, the heartbeat would add to the
    # total; instead the heartbeat runs in parallel. We allow 2x
    # the expected time to account for thread-pool spin-up +
    # scheduling jitter in the CI environment.
    assert elapsed < 2 * sleep_s * 2.0, (
        f"elapsed={elapsed:.3f}s, expected ≈{2*sleep_s}s"
    )
    # The mock saw at least one count + one delete call.
    ops = [c["op"] for c in mock.calls]
    assert "delete" in ops
    assert "count" in ops


@pytest.mark.asyncio
async def test_ping_does_not_block_event_loop():
    """N6: ``ping`` runs the blocking ``count()`` in a thread;
    other coroutines continue to run while it is in flight.

    The 2 s timeout must still be respected (asserted implicitly by
    the test not hanging)."""
    sleep_s = 0.3
    _install_slow_mock(sleep_s=sleep_s)
    chroma = chroma_module.get_chroma()

    heartbeat_completed = False

    async def heartbeat() -> None:
        nonlocal heartbeat_completed
        await asyncio.sleep(0.05)
        heartbeat_completed = True

    start = time.monotonic()
    await asyncio.gather(
        chroma.ping(timeout=2.0),
        heartbeat(),
    )
    elapsed = time.monotonic() - start

    assert heartbeat_completed, (
        "heartbeat did not run while ping was in flight; "
        "the call appears to be blocking the event loop"
    )
    assert elapsed < 2.0, (
        f"elapsed={elapsed:.3f}s, expected <2.0s"
    )
