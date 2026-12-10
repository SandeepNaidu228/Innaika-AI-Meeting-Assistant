"""FR-21: RAG embedding pipeline (Phase 7).

Public surface
--------------
- :class:`Embedder` — wraps ``sentence-transformers`` with a swappable
  encode function for tests. ``embed_texts`` returns one embedding
  per input text.
- :class:`EmbeddingUnavailable` — raised on missing model, network
  failure, or any other unrecoverable error. The route / pipeline
  layer catches this and writes a ``JobRun(EMBED, FAILED, ...)``.
- :func:`chunk_transcript(segments)` — pure function that groups
  consecutive same-speaker segments up to ``~400 tokens`` (with a
  sentence-boundary split on single over-long segments). Returns
  ``list[dict]`` with ``text``, ``source_type``, ``speaker_label``,
  ``start_time``, ``end_time``.
- :func:`build_summary_chunks(summary)` — pure function that produces
  one ``SUMMARY`` chunk + one chunk per decision / next_step.
- :func:`embed_meeting(meeting_id, session)` — the pipeline entry
  point. Loads the meeting + segments + summary, builds chunks,
  embeds them, and writes the rows + ChromaDB vectors.

Chunking strategy
-----------------
Per spec §4 FR-21, the strategy is **not fixed-size**:

1. Group consecutive same-speaker segments up to ~400 tokens (we use
   a conservative ~1600 characters ≈ 400 tokens heuristic; the
   ``sentence-transformers`` tokenizer would be more accurate but
   requires the model to be loaded which would slow tests).
2. If a single segment exceeds the threshold, split on sentence
   boundaries using ``re.split(r'(?<=[.!?])\\s+', text)``.
3. One chunk per ``Summary.decisions[]`` entry (typed ``DECISION``).
4. One chunk per ``Summary.next_steps[]`` entry (typed
   ``ACTION_ITEM``).
5. One chunk containing the ``executive_summary`` (typed
   ``SUMMARY``).

Persistence
-----------
Each chunk becomes one ``EmbeddingChunk`` row + one ChromaDB
``meetings`` collection entry. The ``chunk.id`` (UUID) is used as the
``vector_id`` in ChromaDB. The metadata is
``{meeting_id, source_type, speaker_label, start_time, end_time,
chunk_index}`` per spec.

Concurrent re-embed protection (Phase 8 polish, N11)
----------------------------------------------------
The :func:`embed_meeting` function is serialized per-meeting via a
module-level ``_meeting_locks`` dict keyed on ``meeting_id``. Two
simultaneous calls for the same meeting (e.g. a PATCH on a
transcript segment while the pipeline is also re-embedding) will
queue; the second call will not start until the first one has
finished. This prevents a race where the two calls interleave their
``_clear_existing_chunks`` / ``_create_new_chunks`` steps and end up
with two stale batches of chunks in the DB / ChromaDB.

The lock is created lazily on first use. The dict is bounded (a
single entry per meeting_id) so the memory cost is negligible. The
lock is released even on exception (``async with`` semantics).

Failure semantics
-----------------
- ``EmbeddingUnavailable`` (missing model OR network failure to
  download) → ``JobRun(EMBED, FAILED, "SKIPPED: <reason>")`` and the
  function re-raises. The pipeline caller logs a warning and the
  meeting stays ``READY`` (per spec FR-21).
- Per-chunk embedding failure → log a warning, skip the chunk,
  continue with the rest. The pipeline records a SUCCESS
  ``JobRun(EMBED)`` if at least one chunk was created.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    EmbeddingChunk,
    EmbeddingSourceType,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.services.chroma import get_chroma

logger = logging.getLogger("ama.services.embeddings")

# ---------------------------------------------------------------------------
# Per-meeting lock (Phase 8 polish, N11)
# ---------------------------------------------------------------------------

# A module-level dict that maps meeting_id → ``asyncio.Lock``. The
# lock is created lazily on first use and reused across calls. The
# dict is bounded by the number of distinct meeting_ids the
# application has processed in this process, which is small (tens
# or hundreds, not millions).
_meeting_locks: dict[str, asyncio.Lock] = {}


def _get_meeting_lock(meeting_id: str) -> asyncio.Lock:
    """Return the per-meeting lock, creating it on first use.

    The lock is created with the running event loop, so the dict
    must be accessed from inside the event loop's thread.
    """
    lock = _meeting_locks.get(meeting_id)
    if lock is None:
        lock = asyncio.Lock()
        _meeting_locks[meeting_id] = lock
    return lock


def reset_meeting_locks_for_testing() -> None:
    """Drop all per-meeting locks (tests only)."""
    _meeting_locks.clear()
# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# ~400 tokens ≈ ~1600 characters for English text (4 chars / token is
# the standard rule of thumb). The chunking strategy is documented in
# the spec as "~400 tokens"; we use a character budget to avoid
# loading the tokenizer just for the chunker.
_MAX_CHUNK_CHARS = 1600

# Sentence split rule for over-long single segments.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


# ---------------------------------------------------------------------------
# Backchannel / filler filtering
# ---------------------------------------------------------------------------

# Pure conversational acknowledgments and fillers that carry no
# retrievable information ("yeah", "okay", "so it looks like", ...).
# Whisper-style transcripts are full of these; embedding them pollutes
# the index with low-information chunks that vague questions match
# by generic overlap. We drop them when chunking (and defensively at
# retrieval time).
_BACKCHANNELS: frozenset[str] = frozenset(
    {
        "yeah",
        "yes",
        "yep",
        "yup",
        "ok",
        "okay",
        "okay okay",
        "yeah yeah",
        "cool",
        "cool cool",
        "cool so",
        "right",
        "right right",
        "sure",
        "sure sure",
        "great",
        "perfect",
        "awesome",
        "nice",
        "mhm",
        "mm",
        "mm hmm",
        "mm-hmm",
        "uh huh",
        "uh-huh",
        "hmm",
        "um",
        "uh",
        "so",
        "so so",
        "so it looks like",
        "it looks like",
        "looks like",
        "let's see",
        "let me see",
        "got it",
        "i see",
        "no problem",
        "no worries",
        "sounds good",
        "that works",
        "works for me",
        "alright",
        "all right",
        "interesting",
        "we could look at first",
    }
)


def normalize_chunk_text(text: str) -> str:
    """Lowercase, strip punctuation (keep apostrophes), collapse
    whitespace.

    Shared by the backchannel check and the RAG retriever's
    cross-meeting duplicate detection, so both treat text the same
    way (e.g. "it's" vs "its" stay distinct).
    """
    norm = re.sub(r"[^a-z0-9\s']", " ", (text or "").lower())
    return re.sub(r"\s+", " ", norm).strip()


def is_backchannel(text: str) -> bool:
    """True when ``text`` is pure conversational filler.

    Used by :func:`chunk_transcript` (skip the segment) and by the
    RAG retriever (defensive drop of backchannel chunks that may
    still exist in an older index).
    """
    norm = normalize_chunk_text(text)
    if not norm:
        return True
    return norm in _BACKCHANNELS


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class EmbeddingUnavailable(RuntimeError):  # noqa: N818
    """Raised when the embedding model is missing or unreachable.

    The pipeline catches this, records a FAILED ``JobRun(EMBED)``,
    and re-raises so the caller can decide whether to propagate or
    log + swallow (the spec says the meeting must stay ``READY``).
    """


# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------


# A swappable encoder function. Real implementation loads
# ``sentence-transformers``; tests inject a fake.
EmbedFn = Callable[[list[str]], list[list[float]]]


# ---------------------------------------------------------------------------
# Embedder
# ---------------------------------------------------------------------------


class Embedder:
    """Async-friendly wrapper around ``sentence-transformers.encode``.

    Parameters
    ----------
    model_name:
        The HuggingFace model id (e.g.
        ``sentence-transformers/all-MiniLM-L6-v2``). Defaults to the
        ``EMBEDDING_MODEL`` env var.
    device:
        ``"cpu"`` or ``"cuda"`` (defaults to ``EMBEDDING_DEVICE``).
    embed_fn:
        Inject a custom encode function (tests use this). When
        ``None``, the constructor tries to import
        ``sentence-transformers`` and cache the model.
    """

    def __init__(
        self,
        model_name: str | None = None,
        device: str | None = None,
        *,
        embed_fn: EmbedFn | None = None,
    ) -> None:
        settings = get_settings()
        self.model_name = model_name or settings.embedding_model
        self.device = device or settings.embedding_device
        self._embed_fn: EmbedFn | None = embed_fn
        self._model: Any | None = None
        self._load_attempted = False

    def _ensure_loaded(self) -> EmbedFn:
        """Lazy-load the ``sentence-transformers`` model on first use.

        Raises
        ------
        EmbeddingUnavailable
            If the library is not installed OR the model cannot be
            downloaded. The exception carries the original error
            message; the caller decides whether to skip the meeting
            or to keep the meeting ``READY`` with a FAILED ``JobRun``.
        """
        if self._embed_fn is not None:
            return self._embed_fn
        if self._load_attempted:
            return self._real_encode
        self._load_attempted = True
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "embeddings.library_missing",
                extra={"error": f"{exc.__class__.__name__}: {exc}"},
            )
            raise EmbeddingUnavailable(
                f"sentence-transformers is not installed: {exc}"
            ) from exc
        try:
            self._model = SentenceTransformer(self.model_name, device=self.device)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "embeddings.model_load_failed",
                extra={
                    "model": self.model_name,
                    "error": f"{exc.__class__.__name__}: {exc}",
                },
            )
            raise EmbeddingUnavailable(
                f"failed to load embedding model {self.model_name!r}: {exc}"
            ) from exc
        return self._real_encode

    def _real_encode(self, texts: list[str]) -> list[list[float]]:
        assert self._model is not None
        # ``encode`` is synchronous but the model call is GIL-released
        # for the heavy compute. The pipeline calls this from an async
        # function; we run the call in a thread to avoid blocking the
        # event loop. (Tests use the injected ``embed_fn`` so they
        # don't pay this cost.)
        import concurrent.futures

        model = self._model
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            vectors = pool.submit(
                model.encode,
                texts,
                convert_to_numpy=False,
                show_progress_bar=False,
                normalize_embeddings=True,
            ).result()
        return [list(map(float, vec)) for vec in vectors]

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Return one embedding per input text.

        Empty list is returned when ``sentence-transformers`` is not
        installed (we log a warning) — this is the "graceful skip"
        path so the rest of the app keeps working. Callers that need
        a hard failure should catch ``EmbeddingUnavailable``.

        On a model-load failure, ``EmbeddingUnavailable`` is raised
        so the caller can write a FAILED ``JobRun`` and stop the
        pipeline cleanly.
        """
        if not texts:
            return []
        try:
            encode = self._ensure_loaded()
        except EmbeddingUnavailable as exc:
            # Swallow for the "library missing" case → empty list.
            # The "model download" case is a real network failure
            # and should propagate so the caller records a
            # JobRun(EMBED, FAILED).
            if "is not installed" in str(exc):
                return []
            raise
        try:
            vectors = encode(texts)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "embeddings.encode_failed",
                extra={"error": f"{exc.__class__.__name__}: {exc}"},
            )
            raise EmbeddingUnavailable(
                f"embedding encode failed: {exc}"
            ) from exc
        return vectors


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def _split_long_segment(text: str, max_chars: int) -> list[str]:
    """Split a single over-long segment on sentence boundaries.

    Uses ``re.split(r'(?<=[.!?])\\s+', text)`` per spec. If the
    resulting pieces are still too long (a single sentence longer
    than the budget), they are emitted as-is — the embedding model
    will see the long sentence and produce a vector for it.
    """
    pieces = _SENTENCE_SPLIT.split(text)
    return [p.strip() for p in pieces if p and p.strip()]


def chunk_transcript(segments: list[TranscriptSegment]) -> list[dict[str, Any]]:
    """Group consecutive same-speaker segments up to ``_MAX_CHUNK_CHARS``.

    Each returned dict has ``text``, ``source_type="TRANSCRIPT"``,
    ``speaker_label``, ``start_time``, ``end_time``. The dicts are
    plain (not ORM objects) so the test suite can construct chunks
    from fake segment lists.
    """
    if not segments:
        return []
    # Sort by start_time for determinism; tie-break on id.
    ordered = sorted(segments, key=lambda s: (s.start_time, s.id))

    chunks: list[dict[str, Any]] = []
    # Grouping stays keyed on the raw label (stable identity); the chunk's
    # stored ``speaker_label`` value prefers the human-readable name
    # (e.g. "Preetham") so search / chat citations never show
    # ``SPEAKER_00``-style labels.
    current_speaker: str | None = None
    current_speaker_display: str | None = None
    current_texts: list[str] = []
    current_start: float | None = None
    current_end: float | None = None

    def _flush() -> None:
        nonlocal current_speaker, current_speaker_display, current_texts, current_start, current_end
        if not current_texts or current_speaker is None:
            current_speaker = None
            current_speaker_display = None
            current_texts = []
            current_start = None
            current_end = None
            return
        joined = " ".join(current_texts).strip()
        if joined:
            chunks.append(
                {
                    "text": joined,
                    "source_type": EmbeddingSourceType.TRANSCRIPT,
                    "speaker_label": current_speaker_display or current_speaker,
                    "start_time": current_start,
                    "end_time": current_end,
                }
            )
        current_speaker = None
        current_speaker_display = None
        current_texts = []
        current_start = None
        current_end = None

    for seg in ordered:
        text = (seg.text or "").strip()
        if not text:
            continue
        # Drop pure backchannel / filler segments so the index is not
        # polluted with low-information chunks ("so it looks like").
        if is_backchannel(text):
            continue
        speaker = seg.speaker_label or "SPEAKER_00"
        speaker_display = seg.speaker_name or speaker
        if current_speaker != speaker:
            # New speaker: flush + start a fresh chunk. If the new
            # segment is itself over the budget, split it on
            # sentence boundaries.
            _flush()
            if len(text) > _MAX_CHUNK_CHARS:
                parts = _split_long_segment(text, _MAX_CHUNK_CHARS)
                if parts:
                    first, rest = parts[0], parts[1:]
                    current_speaker = speaker
                    current_speaker_display = speaker_display
                    current_start = seg.start_time
                    current_texts = [first]
                    current_end = seg.end_time
                    for part in rest:
                        chunks.append(
                            {
                                "text": part,
                                "source_type": EmbeddingSourceType.TRANSCRIPT,
                                "speaker_label": speaker_display,
                                "start_time": seg.start_time,
                                "end_time": seg.end_time,
                            }
                        )
                continue
            current_speaker = speaker
            current_speaker_display = speaker_display
            current_start = seg.start_time
            current_texts = [text]
            current_end = seg.end_time
            continue
        # Same speaker; check if appending would overflow the budget.
        prospective = (" ".join(current_texts) + " " + text).strip()
        if len(prospective) > _MAX_CHUNK_CHARS and current_texts:
            _flush()
            # Start a new chunk for this segment. If even a single
            # segment is over the budget, split on sentence
            # boundaries.
            if len(text) > _MAX_CHUNK_CHARS:
                parts = _split_long_segment(text, _MAX_CHUNK_CHARS)
                if parts:
                    first, rest = parts[0], parts[1:]
                    current_speaker = speaker
                    current_speaker_display = speaker_display
                    current_start = seg.start_time
                    current_texts = [first]
                    current_end = seg.end_time
                    for part in rest:
                        chunks.append(
                            {
                                "text": part,
                                "source_type": EmbeddingSourceType.TRANSCRIPT,
                                "speaker_label": speaker_display,
                                "start_time": seg.start_time,
                                "end_time": seg.end_time,
                            }
                        )
            else:
                current_speaker = speaker
                current_speaker_display = speaker_display
                current_start = seg.start_time
                current_texts = [text]
                current_end = seg.end_time
        else:
            current_texts.append(text)
            # Extend the end_time to the segment's end.
            current_end = seg.end_time

    _flush()
    return chunks


def _decode_list(value: str | None) -> list[str]:
    """Decode a JSON-encoded list field stored on the Summary row."""
    import json

    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def build_summary_chunks(summary: Summary | None) -> list[dict[str, Any]]:
    """Build chunks for a meeting's Summary row.

    Returns:
    - One ``SUMMARY`` chunk for the ``executive_summary``.
    - One ``DECISION`` chunk per ``decisions`` entry.
    - One ``ACTION_ITEM`` chunk per ``next_steps`` entry.

    Returns an empty list when ``summary is None`` (the meeting has
    no summary yet, which is the common case for re-embed triggers
    that fire before the summary hook completes).
    """
    if summary is None:
        return []
    chunks: list[dict[str, Any]] = []
    if summary.executive_summary and summary.executive_summary.strip():
        chunks.append(
            {
                "text": summary.executive_summary.strip(),
                "source_type": EmbeddingSourceType.SUMMARY,
                "speaker_label": None,
                "start_time": None,
                "end_time": None,
            }
        )
    for decision in _decode_list(summary.decisions):
        chunks.append(
            {
                "text": decision,
                "source_type": EmbeddingSourceType.DECISION,
                "speaker_label": None,
                "start_time": None,
                "end_time": None,
            }
        )
    for next_step in _decode_list(summary.next_steps):
        chunks.append(
            {
                "text": next_step,
                "source_type": EmbeddingSourceType.ACTION_ITEM,
                "speaker_label": None,
                "start_time": None,
                "end_time": None,
            }
        )
    return chunks


# ---------------------------------------------------------------------------
# Audit / persistence
# ---------------------------------------------------------------------------


async def _record_embed_job(
    meeting_id: str,
    status_value: JobStatus,
    error: str | None,
) -> None:
    """Write a ``JobRun(EMBED)`` audit row in its own session.

    Best-effort: any failure here is logged and swallowed so the
    audit path never breaks the caller.
    """
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.EMBED,
            status=status_value,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=error,
        )
        session.add(job)
        try:
            await session.commit()
        except Exception:  # pragma: no cover - audit is best-effort
            await session.rollback()
            logger.exception(
                "embeddings.audit_failed", extra={"meeting_id": meeting_id}
            )


def _metadata_for(chunk_index: int, chunk: dict[str, Any]) -> dict[str, Any]:
    """Build the ChromaDB metadata dict for a single chunk."""
    source = chunk["source_type"]
    if hasattr(source, "value"):
        source = source.value
    return {
        "meeting_id": chunk.get("meeting_id"),
        "source_type": str(source),
        "speaker_label": chunk.get("speaker_label"),
        "start_time": chunk.get("start_time"),
        "end_time": chunk.get("end_time"),
        "chunk_index": chunk_index,
    }


# ---------------------------------------------------------------------------
# Pipeline entry point
# ---------------------------------------------------------------------------


async def _clear_existing_chunks(meeting_id: str) -> int:
    """Delete existing ``EmbeddingChunk`` rows + ChromaDB vectors for a
    meeting. Returns the number of rows deleted.

    This is the "re-embed" path used by both the pipeline hook and
    the ``PATCH /segments/{id}`` handler.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(EmbeddingChunk).where(
                    EmbeddingChunk.meeting_id == meeting_id
                )
            )
        ).scalars().all()
        count = len(rows)
        for row in rows:
            await session.delete(row)
        await session.commit()
    # Best-effort ChromaDB delete. We do NOT raise on failure; the
    # Postgres delete is the source of truth.
    try:
        await get_chroma().delete_by_meeting_id(meeting_id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "embeddings.chroma_delete_failed",
            extra={"meeting_id": meeting_id},
        )
    return count


async def _load_inputs(
    meeting_id: str,
) -> tuple[Meeting | None, list[TranscriptSegment], Summary | None]:
    """Load meeting + segments + summary in a single session.

    The session is closed before we hand control back so the
    caller's session is not in an open-transaction state.
    """
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(
                select(Meeting).where(Meeting.id == meeting_id)
            )
        ).scalar_one_or_none()
        if meeting is None:
            return None, [], None
        segments = (
            await session.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .order_by(TranscriptSegment.start_time)
            )
        ).scalars().all()
        summary = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalar_one_or_none()
        return meeting, list(segments), summary


async def embed_meeting(
    meeting_id: str,
    session: AsyncSession | None = None,  # noqa: ARG001 - reserved for future
    *,
    embedder: Embedder | None = None,
) -> int:
    """Build + embed + persist chunks for a meeting.

    Parameters
    ----------
    meeting_id:
        UUID of the meeting to embed.
    session:
        Reserved for future use. The function always opens its own
        short-lived sessions for the DB reads + writes.
    embedder:
        Inject a custom ``Embedder`` (tests use this with a fake
        encode function). When ``None``, a default ``Embedder`` is
        constructed.

    Returns
    -------
    int
        The number of chunks created.

    Raises
    ------
    EmbeddingUnavailable
        On missing model or network failure. The caller (pipeline or
        route) is expected to log + record a ``JobRun(EMBED, FAILED)``
        and leave the meeting ``READY``.

    Concurrency
    -----------
    Two simultaneous calls for the same ``meeting_id`` are
    serialized via a per-meeting ``asyncio.Lock`` (Phase 8 polish,
    N11). The second call waits for the first to finish. The lock
    is released even on exception (``async with``).
    """
    settings = get_settings()
    factory = get_session_factory()

    # Phase 8 polish (N11): serialize concurrent re-embeds for the
    # same meeting. Without this, two simultaneous calls would
    # interleave their clear-existing + create-new steps and leave
    # two stale batches of chunks.
    lock = _get_meeting_lock(meeting_id)
    async with lock:
        return await _embed_meeting_locked(
            meeting_id, embedder=embedder, settings=settings, factory=factory
        )


async def _embed_meeting_locked(
    meeting_id: str,
    *,
    embedder: Embedder | None,
    settings,
    factory,
) -> int:
    """Inner ``embed_meeting`` body, run while holding the
    per-meeting lock (Phase 8 polish, N11)."""
    meeting, segments, summary = await _load_inputs(meeting_id)
    if meeting is None:
        logger.warning(
            "embeddings.meeting_not_found", extra={"meeting_id": meeting_id}
        )
        return 0

    # Build the chunk list.
    transcript_chunks = chunk_transcript(segments)
    summary_chunks = build_summary_chunks(summary)
    raw_chunks: list[dict[str, Any]] = transcript_chunks + summary_chunks
    if not raw_chunks:
        logger.info(
            "embeddings.no_chunks", extra={"meeting_id": meeting_id}
        )
        await _record_embed_job(
            meeting_id, JobStatus.SUCCESS, "No chunks to embed."
        )
        return 0

    # Replace any existing chunks for the meeting (re-embed path).
    await _clear_existing_chunks(meeting_id)

    # Embed the chunks. The ``Embedder`` handles the "library
    # missing → empty list" path; anything else propagates as
    # ``EmbeddingUnavailable`` so we can record the FAILED JobRun.
    enc = embedder or Embedder()
    texts = [c["text"] for c in raw_chunks]
    try:
        vectors = await enc.embed_texts(texts)
    except EmbeddingUnavailable as exc:
        await _record_embed_job(
            meeting_id,
            JobStatus.FAILED,
            f"SKIPPED: {exc}",
        )
        raise

    if not vectors or len(vectors) != len(raw_chunks):
        # Library missing → graceful skip. Record a SKIPPED JobRun
        # and return 0 (the meeting stays READY, search/chat
        # degrade to the existing ``EmbeddingChunk`` rows from any
        # earlier successful runs, OR to the keyword fallback).
        await _record_embed_job(
            meeting_id,
            JobStatus.FAILED,
            "SKIPPED: embeddings library not installed; no vectors produced",
        )
        logger.warning(
            "embeddings.no_vectors",
            extra={"meeting_id": meeting_id, "chunks": len(raw_chunks)},
        )
        return 0

    # Per-chunk persistence loop. We isolate failures so one bad
    # chunk does not abort the batch (parity with the Phase 6 Jira
    # hook and the Phase 2 SMTP isolation pattern).
    chroma = get_chroma()
    created = 0
    for i, (chunk, vector) in enumerate(zip(raw_chunks, vectors, strict=True)):
        try:
            chunk_id = str(uuid.uuid4())
            row = EmbeddingChunk(
                id=chunk_id,
                meeting_id=meeting_id,
                chunk_index=i,
                text=chunk["text"],
                vector_id=chunk_id,
                source_type=chunk["source_type"],
                speaker_label=chunk.get("speaker_label"),
                start_time=chunk.get("start_time"),
                end_time=chunk.get("end_time"),
                created_at=datetime.utcnow(),
            )
            async with factory() as session:
                session.add(row)
                await session.commit()
            # Write the vector to ChromaDB. We do this AFTER the
            # DB write so a ChromaDB failure does not leave an
            # orphan row pointing at a missing vector.
            meta = _metadata_for(i, {**chunk, "meeting_id": meeting_id})
            try:
                await chroma.add_chunks(
                    ids=[chunk_id],
                    embeddings=[vector],
                    documents=[chunk["text"]],
                    metadatas=[meta],
                )
            except Exception as exc:  # noqa: BLE001
                # Roll back the DB row so the two stores stay
                # consistent. Log the failure and continue.
                logger.warning(
                    "embeddings.chroma_upsert_failed",
                    extra={
                        "meeting_id": meeting_id,
                        "chunk_id": chunk_id,
                        "error": f"{exc.__class__.__name__}: {exc}",
                    },
                )
                async with factory() as session:
                    row = (
                        await session.execute(
                            select(EmbeddingChunk).where(
                                EmbeddingChunk.id == chunk_id
                            )
                        )
                    ).scalar_one_or_none()
                    if row is not None:
                        await session.delete(row)
                        await session.commit()
                continue
            created += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "embeddings.chunk_failed",
                extra={
                    "meeting_id": meeting_id,
                    "chunk_index": i,
                    "error": f"{exc.__class__.__name__}: {exc}",
                },
            )
            continue

    # Audit: SUCCESS with the chunk count, FAILED if nothing was
    # created (every chunk failed).
    if created > 0:
        await _record_embed_job(
            meeting_id,
            JobStatus.SUCCESS,
            f"Embedded {created}/{len(raw_chunks)} chunk(s).",
        )
    else:
        await _record_embed_job(
            meeting_id,
            JobStatus.FAILED,
            f"All {len(raw_chunks)} chunk(s) failed to persist.",
        )
    logger.info(
        "embeddings.done",
        extra={
            "meeting_id": meeting_id,
            "chunks": created,
            "total": len(raw_chunks),
            "similarity_threshold": settings.chat_similarity_threshold,
        },
    )
    return created


# ---------------------------------------------------------------------------
# Index integrity (startup repair)
# ---------------------------------------------------------------------------


async def _db_chunk_row_count() -> int:
    """Total ``EmbeddingChunk`` rows belonging to READY meetings.

    Only READY meetings are compared against the vector store because
    (a) ``reindex_ready_meetings`` only rebuilds READY meetings, and
    (b) chat/search retrieval only ever queries READY meetings — so
    chunks left behind by a FAILED/PROCESSING meeting are never served
    and must not keep the drift check permanently true (which would
    reindex on every startup).
    """
    factory = get_session_factory()
    async with factory() as session:
        value = await session.scalar(
            select(func.count())
            .select_from(EmbeddingChunk)
            .join(Meeting, Meeting.id == EmbeddingChunk.meeting_id)
            .where(Meeting.status == MeetingStatus.READY)
        )
    return int(value or 0)


async def index_drifted() -> bool:
    """Detect a broken search index without guessing.

    Returns ``True`` when the vector store holds far fewer vectors
    than the DB says exist for READY meetings, or when ChromaDB is
    empty while READY meetings have transcript content that was
    never indexed. This covers the failure mode where a collection
    self-heal wipe (or a failed embed job) leaves ChromaDB empty
    while ``EmbeddingChunk`` rows remain — which makes chat/search
    silently return "nothing found" even though the data exists.

    Never raises: any error here just means "not drifted" so
    startup is never blocked by the check.
    """
    try:
        chroma = get_chroma()
        if not chroma.available:
            return False
        db_rows = await _db_chunk_row_count()
        chroma_count = await chroma.count()
        # Hard mismatch: Chroma holds far fewer vectors than the DB
        # says exist for READY meetings.
        if db_rows > 0 and chroma_count < db_rows * 0.5:
            return True
        # Soft mismatch: no chunks anywhere, but READY meetings exist
        # with transcript segments that should have been indexed.
        # We require actual content (not just a READY row) so a
        # content-less meeting does not trigger a reindex on every
        # startup forever.
        if chroma_count == 0 and db_rows == 0:
            factory = get_session_factory()
            async with factory() as session:
                row = (
                    await session.execute(
                        select(TranscriptSegment.meeting_id)
                        .join(
                            Meeting,
                            Meeting.id == TranscriptSegment.meeting_id,
                        )
                        .where(Meeting.status == MeetingStatus.READY)
                        .where(
                            ~TranscriptSegment.meeting_id.in_(
                                select(EmbeddingChunk.meeting_id).distinct()
                            )
                        )
                        .limit(1)
                    )
                ).scalars().first()
            return row is not None
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "embeddings.drift_check_failed",
            extra={"error": f"{exc.__class__.__name__}: {exc}"},
        )
        return False


async def reindex_ready_meetings() -> dict[str, int]:
    """Re-embed every READY meeting (idempotent, per-meeting lock).

    ``embed_meeting`` clears existing chunks for the meeting first,
    so this rebuilds the vector store to match the transcript data
    even when the DB rows were already correct. Returns a small
    stats dict for logging.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Meeting.id).where(Meeting.status == MeetingStatus.READY)
            )
        ).scalars().all()
    meeting_ids = list(rows)
    stats = {"total": len(meeting_ids), "reindexed": 0, "skipped": 0, "failed": 0}
    for meeting_id in meeting_ids:
        try:
            created = await embed_meeting(meeting_id)
            if created > 0:
                stats["reindexed"] += 1
            else:
                stats["skipped"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            logger.warning(
                "embeddings.reindex_meeting_failed",
                extra={
                    "meeting_id": meeting_id,
                    "error": f"{exc.__class__.__name__}: {exc}",
                },
            )
    logger.info("embeddings.reindex_done", extra=stats)
    return stats
