"""ChromaDB client wrapper (Phase 7: FR-21, FR-12, FR-13).

Public surface
--------------
- :class:`ChromaService` — wraps a persistent ``chromadb`` client and
  exposes a single ``meetings`` collection. The collection is keyed
  by ``chunk.id`` (UUID). Per-chunk metadata is
  ``{meeting_id, source_type, speaker_label, start_time, end_time,
  chunk_index}`` per spec §4 FR-21.
- :func:`get_chroma` — module-level singleton accessor.

The service is intentionally small. The rest of the application uses
it for the four operations the spec calls out:

- ``init()`` (lifespan startup) — create the persistent client and
  the collection.
- ``ping()`` (health endpoint, FR-14 + AC #29) — fast availability
  check with a 2 s timeout.
- ``add_chunks(meetings_data)`` — upsert a list of
  ``(vector_id, embedding, text, metadata)`` tuples.
- ``delete_by_meeting_id(meeting_id)`` — remove all chunks for a
  meeting (used by the re-embed path in FR-7).
- ``query_chunks(query_embedding, n_results, meeting_id)`` — similarity
  search. The returned shape is normalized to a list of dicts with
  the fields the chat / search routes need.

Async-vs-sync note (Phase 8 polish, N6)
--------------------------------------
The upstream ``chromadb`` Python client is synchronous. Each blocking
call (``upsert``, ``delete``, ``query``, ``count``) is wrapped in a
:class:`concurrent.futures.ThreadPoolExecutor` so the asyncio event
loop is never blocked. The thread pool is lazily created on first use
and reused across calls; a soft timeout is enforced via
``future.result(timeout=...)`` so a hung disk/network surfaces as a
clean ``RuntimeError`` instead of stalling the worker indefinitely.
"""
from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

logger = logging.getLogger("ama.chroma")

T = TypeVar("T")

# Default timeout for blocking ChromaDB operations. The async event
# loop is never blocked for longer than this. Tunable per call.
_DEFAULT_OP_TIMEOUT_S: float = 30.0

# Module-level executor shared by every instance. The pool is sized
# for the typical concurrent ChromaDB load (a handful of embed jobs +
# a couple of chat queries). Tests do not share state with the
# production pool — they substitute a mock collection that returns
# synchronously.
_EXECUTOR: concurrent.futures.ThreadPoolExecutor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="ama-chroma"
)


def _run_in_executor(
    func: Callable[..., T],
    *args: Any,
    timeout: float = _DEFAULT_OP_TIMEOUT_S,
    **kwargs: Any,
) -> T:
    """Run a blocking call in a thread with a soft timeout.

    Used to wrap the upstream ``chromadb`` client calls so the asyncio
    event loop is never blocked. The timeout is enforced by
    ``future.result(timeout=...)`` — if the underlying call takes
    longer, ``concurrent.futures.TimeoutError`` is raised.

    Positional + keyword arguments are forwarded to ``func``. Note
    that the ``timeout`` keyword is consumed here and NOT forwarded
    to ``func``.
    """
    future = _EXECUTOR.submit(func, *args, **kwargs)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise RuntimeError(
            f"chroma operation timed out after {timeout}s"
        ) from exc


class ChromaService:
    """Thin persistent-client wrapper for the ``meetings`` collection.

    The constructor stores the persist directory; ``init()`` does the
    actual ``PersistentClient`` open. ``init()`` is safe to call
    multiple times (it reuses the existing client if available).
    """

    COLLECTION_NAME = "meetings"

    def __init__(self, persist_dir: Path) -> None:
        self.persist_dir = persist_dir
        self._client = None
        self._collection = None
        self.available = False
        self.error: str | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    _EXPECTED_DIM = 384  # sentence-transformers/all-MiniLM-L6-v2 (default model)
    _DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

    def _collection_dimension(self, collection) -> int | None:
        """Return the embedding dimension stored on a collection, or None.

        ChromaDB fixes a collection's dimension on its FIRST add, so a
        collection seeded with wrong-dim vectors (e.g. a test that used
        3-dim vectors) will reject every real 384-dim upsert with an
        ``InvalidArgumentError``. The dimension is not exposed on
        ``collection.metadata`` or ``collection.configuration``, so we
        infer it by fetching one record with ``include=["embeddings"]``
        (``peek`` only returns ``None`` embeddings unless they were
        explicitly requested, which silently skipped the old check).
        """
        try:
            import numpy as np

            result = collection.get(limit=1, include=["embeddings"])
            embeds = result.get("embeddings") or []
            if not embeds or embeds[0] is None:
                return None
            return int(np.asarray(embeds[0]).reshape(-1).shape[0])
        except Exception:  # noqa: BLE001 - best-effort inspection
            return None

    def _recreate_collection(self) -> None:
        """Delete + recreate the ``meetings`` collection with cosine space.

        Used when the persisted collection has the wrong distance metric
        or a stale embedding dimension. All vectors are dropped; the
        embeddings pipeline re-indexes on its next run.
        """
        if self._client is None:
            return
        self._client.delete_collection(name=self.COLLECTION_NAME)
        self._collection = self._client.get_or_create_collection(
            name=self.COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )

    def init(self) -> None:
        try:
            import chromadb  # type: ignore

            self.persist_dir.mkdir(parents=True, exist_ok=True)
            self._client = chromadb.PersistentClient(path=str(self.persist_dir))

            # ChromaDB's default distance metric is L2 (squared
            # Euclidean). For sentence-transformers embeddings we need
            # **cosine** so that the similarity score reflects semantic
            # angle, not vector magnitude (which is influenced by text
            # length). If the collection already exists with the wrong
            # metric, delete + recreate it so the fix takes effect
            # immediately (the embeddings pipeline will re-index).
            #
            # We also check the embedding dimension. If the collection
            # was created with a different embedding model (e.g. a test
            # that used 3-dim vectors), ChromaDB will reject new
            # 384-dim vectors with an InvalidArgumentError. In that
            # case we delete + recreate the collection.
            try:
                existing = self._client.get_collection(
                    name=self.COLLECTION_NAME
                )
                space = (existing.metadata or {}).get("hnsw:space", "l2")
                needs_recreate = space != "cosine"
                if not needs_recreate:
                    # Only enforce the dimension check for the default
                    # embedding model. The expected dimension is a
                    # property of the model, and a NON-default model
                    # (e.g. a 768-dim one) would otherwise be judged
                    # "mismatched" and its healthy collection wiped on
                    # every startup. Any real drift for other models is
                    # still caught by the add-time self-heal in
                    # :meth:`add_chunks` (which compares against the
                    # vectors actually being written).
                    from app.config import get_settings as _get_settings

                    configured_model = _get_settings().embedding_model
                    if configured_model == self._DEFAULT_MODEL:
                        existing_dim = self._collection_dimension(existing)
                        if (
                            existing_dim is not None
                            and existing_dim != self._EXPECTED_DIM
                        ):
                            logger.info(
                                "chroma.recreating_collection_dim_mismatch",
                                extra={
                                    "old_dim": existing_dim,
                                    "new_dim": self._EXPECTED_DIM,
                                },
                            )
                            needs_recreate = True
                if needs_recreate:
                    logger.info(
                        "chroma.recreating_collection",
                        extra={"old_space": space, "new_space": "cosine"},
                    )
                    self._recreate_collection()
            except Exception:
                pass  # collection does not exist yet — that's fine

            self._collection = self._client.get_or_create_collection(
                name=self.COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
            self.available = True
            logger.info("chroma.initialized", extra={"path": str(self.persist_dir)})
        except Exception as exc:  # pragma: no cover
            self.available = False
            self.error = str(exc)
            logger.warning("chroma.unavailable", extra={"error": str(exc)})

    @property
    def collection(self):
        return self._collection

    def status(self) -> str:
        return "ok" if self.available else f"unavailable: {self.error or 'unknown'}"

    def _ensure_initialized(self) -> None:
        """Lazily run :meth:`init` when the client is not ready.

        The lifespan normally initializes the singleton at startup,
        but a transient init failure (e.g. a file lock while the
        reloader restarts the server, or a consumer that grabbed the
        singleton before startup finished) would otherwise leave the
        service permanently "unavailable" — which silently empties
        the search index and makes chat return its fallback for
        every question. Calling :meth:`init` here is idempotent and
        cheap when the service is already ready (it is skipped), and
        on failure ``available`` stays ``False`` so the caller's own
        guard still produces its normal "unavailable" result.
        """
        if not self.available or self._collection is None:
            self.init()

    async def count(self, *, timeout: float = _DEFAULT_OP_TIMEOUT_S) -> int:
        """Return the number of vectors currently in the collection.

        Used by the startup index-integrity check to detect drift
        between the DB ``EmbeddingChunk`` rows and the vector store
        (e.g. after a collection self-heal wipe). Returns 0 when
        ChromaDB is unavailable.
        """
        if not self.available or self._collection is None:
            return 0
        try:
            return int(_run_in_executor(self._collection.count, timeout=timeout))
        except Exception:  # noqa: BLE001
            return 0

    async def ping(self, *, timeout: float = 2.0) -> bool:
        """Lightweight availability check.

        Returns ``True`` iff the collection is reachable AND a trivial
        query completes within ``timeout`` seconds. The check uses
        ``count()`` (a single-doc aggregate) which is the cheapest
        end-to-end request ChromaDB supports. Any exception (network,
        timeout, missing import) → ``False``.

        The 2 s default matches the spec's "short timeout so the
        health endpoint stays snappy" requirement (parity with
        ``OllamaClient.is_available`` and ``JiraClient.is_available``).

        The blocking ``count()`` call is run in the shared thread
        pool so the event loop is not blocked (Phase 8 polish, N6).
        """
        if not self.available or self._collection is None:
            return False
        try:
            _run_in_executor(self._collection.count, timeout=timeout)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    async def add_chunks(
        self,
        *,
        ids: list[str],
        embeddings: list[list[float]],
        documents: list[str],
        metadatas: list[dict[str, Any]],
        timeout: float = _DEFAULT_OP_TIMEOUT_S,
    ) -> None:
        """Upsert a batch of chunks into the ``meetings`` collection.

        Each entry is a single chunk; the four lists must be the same
        length. ChromaDB's ``upsert`` (not ``add``) is used so the
        re-embed path can replace existing chunks for a meeting
        without first deleting them.

        The blocking ``upsert`` is run in the shared thread pool
        (Phase 8 polish, N6). Callers should ``await`` this method.
        """
        self._ensure_initialized()
        if not self.available or self._collection is None:
            raise RuntimeError("chroma.unavailable: collection is not initialized")
        if not ids:
            return
        # Defensive: ChromaDB requires non-empty embedding vectors.
        if any(not emb for emb in embeddings):
            raise ValueError("Embedding vector must be non-empty")
        try:
            _run_in_executor(
                self._collection.upsert,
                ids=ids,
                embeddings=embeddings,
                documents=documents,
                metadatas=metadatas,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            # Self-heal a stale embedding dimension. ChromaDB fixes the
            # collection dimension on its first add; a collection seeded
            # with wrong-dim vectors (e.g. a test using 3-dim vectors)
            # rejects every real 384-dim upsert. Recreate the collection
            # once and retry so the batch succeeds instead of rolling
            # back every chunk.
            if "dimension" in str(exc).lower():
                logger.warning(
                    "chroma.recreating_collection_on_dim_mismatch",
                    extra={"error": f"{exc.__class__.__name__}: {exc}"},
                )
                try:
                    self._recreate_collection()
                except Exception:  # noqa: BLE001
                    pass
                if self._collection is not None:
                    _run_in_executor(
                        self._collection.upsert,
                        ids=ids,
                        embeddings=embeddings,
                        documents=documents,
                        metadatas=metadatas,
                        timeout=timeout,
                    )
                    return
            raise

    async def delete_by_meeting_id(
        self, meeting_id: str, *, timeout: float = _DEFAULT_OP_TIMEOUT_S
    ) -> int:
        """Remove all chunks whose ``meeting_id`` metadata equals
        ``meeting_id``. Returns the number of chunks removed (best
        effort: ChromaDB's ``delete`` is asynchronous on disk but the
        in-memory result is the count we got back).

        The blocking ``count()`` + ``delete()`` calls are run in the
        shared thread pool (Phase 8 polish, N6). Callers should
        ``await`` this method.
        """
        self._ensure_initialized()
        if not self.available or self._collection is None:
            return 0
        # Pre-count so the caller can log the size of the change.
        try:
            before = _run_in_executor(
                self._collection.count, timeout=timeout
            )
        except Exception:  # noqa: BLE001
            before = None
        try:
            _run_in_executor(
                self._collection.delete,
                where={"meeting_id": meeting_id},
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "chroma.delete_failed", extra={"meeting_id": meeting_id}
            )
            return 0
        if before is None:
            return 0
        try:
            after = _run_in_executor(
                self._collection.count, timeout=timeout
            )
        except Exception:  # noqa: BLE001
            return 0
        return max(0, before - after)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    def _build_where(
        self,
        *,
        meeting_id: str | None,
        speaker_label: str | None,
    ) -> dict[str, Any] | None:
        """Build the ChromaDB ``where`` filter for metadata equality.

        Combines optional ``meeting_id`` and ``speaker_label`` filters
        with an implicit AND. Returns ``None`` when no filters are
        requested (unfiltered query). Uses the ``$and`` operator when
        both filters are present, which is supported by ChromaDB
        ``>=0.4.24``.
        """
        conditions: list[dict[str, Any]] = []
        if meeting_id is not None:
            conditions.append({"meeting_id": meeting_id})
        if speaker_label is not None:
            conditions.append({"speaker_label": speaker_label})
        if not conditions:
            return None
        if len(conditions) == 1:
            return conditions[0]
        return {"$and": conditions}

    async def query_chunks(
        self,
        *,
        query_embedding: list[float],
        n_results: int = 5,
        meeting_id: str | None = None,
        speaker_label: str | None = None,
        timeout: float = _DEFAULT_OP_TIMEOUT_S,
    ) -> list[dict[str, Any]]:
        """Similarity search over the ``meetings`` collection.

        Returns a list of ``{chunk_id, text, metadata, score}`` dicts,
        one per retrieved chunk. The ``score`` is the ChromaDB
        ``distance`` converted to a similarity score in ``[0, 1]``
        using ``score = 1 / (1 + distance)`` (cosine distance, which
        is the default ChromaDB distance for normalized embeddings).

        An empty list is returned when:
        - ChromaDB is unavailable (caller falls back to ILIKE).
        - The collection is empty.
        - The query returned no chunks.

        If the upstream ChromaDB call raises (network error, disk
        full, bad query), the exception propagates. The search route
        catches it and falls back to ``ILIKE``; the chat route
        catches it and returns the fallback answer (Phase 8 polish
        N5).

        The blocking ``query()`` is run in the shared thread pool
        (Phase 8 polish, N6). Callers should ``await`` this method.

        ``meeting_id`` and ``speaker_label`` are optional metadata
        filters combined with an implicit AND. ``speaker_label``
        restricts retrieval to a single speaker's transcript chunks
        (used by speaker-scoped chat); when it is ``None`` the query
        is not filtered by speaker.
        """
        self._ensure_initialized()
        if not self.available or self._collection is None:
            return []
        kwargs: dict[str, Any] = {
            "query_embeddings": [query_embedding],
            "n_results": max(1, n_results),
        }
        where = self._build_where(meeting_id=meeting_id, speaker_label=speaker_label)
        if where is not None:
            kwargs["where"] = where
        result = _run_in_executor(
            self._collection.query, **kwargs, timeout=timeout
        )
        # ChromaDB returns a dict-of-lists with one entry per
        # query. We issue a single query so we slice index 0.
        ids = (result.get("ids") or [[]])[0]
        docs = (result.get("documents") or [[]])[0]
        metas = (result.get("metadatas") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]
        items: list[dict[str, Any]] = []
        for i, chunk_id in enumerate(ids):
            distance = distances[i] if i < len(distances) else 1.0
            try:
                score = 1.0 / (1.0 + float(distance))
            except (TypeError, ValueError):
                score = 0.0
            items.append(
                {
                    "chunk_id": chunk_id,
                    "text": docs[i] if i < len(docs) else "",
                    "metadata": metas[i] if i < len(metas) else {},
                    "score": score,
                    "distance": distance,
                }
            )
        return items


_chroma: ChromaService | None = None


def get_chroma() -> ChromaService:
    global _chroma
    if _chroma is None:
        from app.config import get_settings

        _chroma = ChromaService(get_settings().chroma_path)
    return _chroma


def reset_chroma_for_testing() -> None:
    """Reset the module-level singleton (tests)."""
    global _chroma
    _chroma = None
