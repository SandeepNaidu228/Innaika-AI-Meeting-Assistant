"""Transcription engines (turbo mode).

Public surface
--------------
- :func:`transcribe_file` — the main entry point used by the pipeline.
  Dispatches in priority order:
    1. **Groq cloud transcription** when ``GROQ_API_KEY`` is set
       (~200x realtime; a 42-min file transcribes in about a minute).
       Long audio is chunked client-side to stay under the free-tier
       25MB request limit. Any failure falls back to the local engine.
    2. **Parallel local faster-whisper** — the audio is split into
       chunks and transcribed concurrently (one CTranslate2 model
       instance per worker). This is the default fast path on
       CPU-only machines.
    3. **Single-instance local faster-whisper** — used for short audio
       (parallel chunking would cost more than it saves) and as the
       final fallback.
- :func:`whisper_is_available` — cheap availability probe.
- :func:`release_whisper_model` — drop the cached Whisper model + free its
  heap so pyannote (which loads its own models next) has enough RAM.
- :class:`TranscriptionResult` / :class:`TranscriptSegmentResult` /
  :class:`TranscriptWord` — result dataclasses.

Performance notes (measured on a 4-core i5-8350U laptop)
---------------------------------------------------------
- Old path (``word_timestamps=True`` + network model check on load):
  42.7-min audio took ~21 min (0.5x realtime).
- Same engine with ``word_timestamps=False`` and
  ``local_files_only=True`` (model cached): ~5 min (8.5x realtime);
  model load drops from ~140s to ~1s.
- 4-way parallel chunked transcription: ~3.3 min (12.8x realtime) with
  the ``base`` model, no word timestamps.

Quality mode (the current default) trades some of that speed for
completeness: ``medium`` model + beam 5 + word timestamps roughly
multiply CPU time by 2-4x vs the old ``base``-greedy fast path, but
word timestamps are required for per-speaker segment splitting (see
``app/services/diarize.py``), so the extra cost buys the Teams-like
transcript. Set ``WHISPER_MODEL=small`` / ``WHISPER_BEAM_SIZE=1`` /
``WHISPER_WORD_TIMESTAMPS=false`` to restore the old fast profile.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("ama.transcribe")


@dataclass
class TranscriptWord:
    start: float
    end: float
    text: str
    probability: float


@dataclass
class TranscriptSegmentResult:
    start: float
    end: float
    text: str
    confidence: float | None = None
    words: list[TranscriptWord] | None = None


@dataclass
class TranscriptionResult:
    language: str
    duration: float
    segments: list[TranscriptSegmentResult]


class TranscribeError(RuntimeError):
    pass


class WhisperUnavailableError(RuntimeError):
    pass


class GroqTranscriptionError(RuntimeError):
    """Raised when the optional Groq transcription path fails.

    The caller (:func:`transcribe_file`) catches this and falls back to
    the local faster-whisper engine, so a Groq outage / quota limit /
    network failure never blocks the pipeline.
    """


# ---------------------------------------------------------------------------
# Model loading (cached single-instance path)
# ---------------------------------------------------------------------------

# Module-level model cache so we don't reload the model on every call.
# The key is (model_name, device, compute_type, cpu_threads, local_files_only).
_whisper_models: dict[tuple[str, str, str, int, bool], object] = {}

# CTranslate2 Whisper models are NOT safe for concurrent ``transcribe``
# calls (see the parallel-worker note in ``_transcribe_chunk_worker``), yet
# the cached single instance is shared across pipeline tasks when several
# meetings upload at the same time. A lock around creating and using the
# shared instance serializes those calls so concurrent uploads cannot
# corrupt the model and crash the newer meeting. Reading/writing the dict is
# also guarded so two tasks cannot both build the model simultaneously.
_whisper_model_lock = threading.Lock()


def release_whisper_model() -> None:
    """Drop all cached WhisperModel instances and reclaim their heap.

    The pipeline transcribes *before* diarization (sequential mode). The
    cached ``medium`` Whisper model is only needed during transcription;
    keeping it resident while pyannote later loads its own (memory-hungry)
    WavLM + segmentation models means BOTH heavy model stacks share the
    process, which on RAM-constrained CPU-only machines pushes the process
    past system RAM and triggers ``mkl_malloc: failed to allocate memory``
    during diarization.

    Calling this between transcription and diarization frees ~1.5-2GB of
    heap so pyannote can run. The next meeting that needs Whisper simply
    reloads it (fast with ``local_files_only=True``). It is safe to call
    anytime; it is a no-op when no models are cached.
    """
    global _whisper_models
    with _whisper_model_lock:
        if _whisper_models:
            _whisper_models = {}
            logger.info("transcribe.release_whisper_model")
    try:
        import gc

        gc.collect()
    except Exception:  # noqa: BLE001 - best-effort
        pass


def _build_whisper_model(
    model_name: str,
    device: str,
    compute_type: str,
    cpu_threads: int,
    local_files_only: bool,
):
    """Create a fresh faster-whisper model instance.

    ``local_files_only=True`` avoids the HF-hub network round-trip on
    load (minutes on slow/offline machines when the model is cached);
    if the model is not cached yet we retry with the network path so a
    first run on a fresh machine still works.
    """
    from faster_whisper import WhisperModel

    try:
        return WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
            num_workers=1,
            local_files_only=local_files_only,
        )
    except Exception as exc:  # noqa: BLE001 - retry with the network path
        logger.warning(
            "transcribe.local_load_failed_retrying_online",
            extra={"model": model_name, "error": f"{exc.__class__.__name__}: {exc}"},
        )
        # Model not cached locally (or a transient hub error) — allow
        # the normal network download path as a fallback.
        return WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
            num_workers=1,
        )


def _get_whisper_model(
    model_name: str, device: str, compute_type: str, cpu_threads: int,
    local_files_only: bool = True,
):
    """Return a cached WhisperModel instance, creating it on first use.

    ``compute_type="int8"`` + explicit ``cpu_threads`` matter a lot on
    CPU-only boxes: float32 runs memory-bandwidth bound and uses only
    half the cores by default, which is roughly 2-4x slower than the
    int8 path.
    """
    key = (model_name, device, compute_type, cpu_threads, local_files_only)
    with _whisper_model_lock:
        if key not in _whisper_models:
            _whisper_models[key] = _build_whisper_model(
                model_name, device, compute_type, cpu_threads, local_files_only
            )
    return _whisper_models[key]


def whisper_is_available() -> bool:
    try:
        from faster_whisper import WhisperModel  # noqa: F401

        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Shared transcription
# ---------------------------------------------------------------------------


def _segment_confidence(seg) -> float | None:
    """Derive a 0..1 confidence for a segment.

    With word timestamps the average word probability is used (the old
    behavior). Without them we use ``exp(avg_logprob)`` — the geometric
    mean token probability — which costs nothing extra.
    """
    if getattr(seg, "words", None):
        words = list(seg.words)
        if words:
            return round(sum(float(w.probability) for w in words) / len(words), 4)
    avg_logprob = getattr(seg, "avg_logprob", None)
    if avg_logprob is not None:
        return round(math.exp(min(0.0, float(avg_logprob))), 4)
    return None


def _transcribe_kwargs(settings) -> dict:
    """Build the ``model.transcribe`` kwargs from settings.

    Quality-focused defaults (see ``config.py`` for the reasoning):
    beam 5 instead of greedy, a gentler Silero VAD threshold, relaxed
    no-speech / log-prob skip bars so quiet speech is kept, and
    previous-text conditioning with an n-gram repetition guard. The
    temperature fallback list re-decodes low-confidence segments with
    higher temperatures, which recovers content the first pass drops.
    """
    # Pin the language when configured (default "en"). Without this,
    # faster-whisper auto-detects per file and on noisy/silent audio it
    # misdetects (Armenian, Hindi, ...) and hallucinates that script.
    kwargs = {
        "beam_size": settings.whisper_beam_size,
        "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
        "vad_filter": settings.whisper_vad_filter,
        "vad_parameters": {"threshold": settings.whisper_vad_threshold},
        "no_speech_threshold": settings.whisper_no_speech_threshold,
        "log_prob_threshold": settings.whisper_log_prob_threshold,
        "condition_on_previous_text": settings.whisper_condition_on_previous_text,
        "no_repeat_ngram_size": settings.whisper_no_repeat_ngram_size,
        "word_timestamps": settings.whisper_word_timestamps,
    }
    if settings.whisper_language:
        kwargs["language"] = settings.whisper_language
    return kwargs


def _transcribe_model(model, audio_path: Path, transcribe_kwargs: dict) -> TranscriptionResult:
    """Run the model on one audio file and build a TranscriptionResult."""
    segments_iter, info = model.transcribe(
        str(audio_path),
        **transcribe_kwargs,
    )
    segments: list[TranscriptSegmentResult] = []
    for seg in segments_iter:
        # Word data is only populated when ``word_timestamps`` is enabled
        # in the decode kwargs (``settings.whisper_word_timestamps``).
        words: list[TranscriptWord] | None = None
        if seg.words:
            words = [
                TranscriptWord(
                    start=float(w.start),
                    end=float(w.end),
                    text=w.word,
                    probability=float(w.probability),
                )
                for w in seg.words
            ]
        segments.append(
            TranscriptSegmentResult(
                start=float(seg.start),
                end=float(seg.end),
                text=seg.text,
                confidence=_segment_confidence(seg),
                words=words,
            )
        )
    return TranscriptionResult(
        language=info.language,
        duration=float(info.duration) if info.duration else 0.0,
        segments=segments,
    )


def audio_duration(path: Path | str) -> float | None:
    """Public wrapper around :func:`_audio_duration`."""
    return _audio_duration(Path(path))


def _audio_duration(path: Path) -> float | None:
    """Return the audio duration in seconds (ffprobe, then wave), or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if out.returncode == 0 and out.stdout.strip():
            return float(out.stdout.strip())
    except Exception:  # noqa: BLE001 - fall through to wave
        pass
    try:
        with wave.open(str(path), "rb") as wf:
            return wf.getnframes() / wf.getframerate()
    except Exception:  # noqa: BLE001
        return None


def _norm_boundary_text(text: str) -> str:
    """Normalize a boundary segment's text for duplicate comparison.

    Case + whitespace-insensitive, so "There." vs "there" from the two
    overlapping chunk transcriptions compare equal.
    """
    return "".join(text.split()).lower()


def _same_boundary_text(a: str, b: str) -> bool:
    """True when two overlapping chunk-boundary segments are the same
    utterance (a duplicated re-transcription of the overlap tail)."""
    na, nb = _norm_boundary_text(a), _norm_boundary_text(b)
    if not na or not nb:
        return False
    # Exact match, or one is a strict prefix of the other (the overlap
    # tail is often cut mid-sentence by one of the two chunks).
    return na == nb or na.startswith(nb) or nb.startswith(na)


def _split_audio(
    path: Path, out_dir: Path, chunk_seconds: float, suffix: str
) -> list[tuple[Path, float]]:
    """Split audio into ``chunk_seconds`` pieces via ffmpeg.

    Returns ``[(chunk_path, offset_seconds), ...]`` or ``[]`` when
    ffmpeg is unavailable or a chunk fails.
    """
    if shutil.which("ffmpeg") is None:
        return []
    duration = _audio_duration(path)
    if duration is None or duration <= 0:
        return []
    n = max(1, math.ceil(duration / chunk_seconds))
    chunk_len = duration / n
    chunks: list[tuple[Path, float]] = []
    for i in range(n):
        out = out_dir / f"chunk_{i:03d}.{suffix}"
        try:
            result = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-i", str(path),
                    "-ss", str(round(i * chunk_len, 2)),
                    "-t", str(round(chunk_len + 0.5, 2)),
                    "-ac", "1", "-ar", "16000",
                    str(out),
                ],
                capture_output=True,
                timeout=600,
            )
        except Exception:  # noqa: BLE001
            return []
        if result.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            return []
        chunks.append((out, i * chunk_len))
    return chunks


# Chunks are split with a small ``+0.5s`` tail extension so the last
# word of a chunk is never truncated. That makes consecutive chunks
# overlap slightly, so the merge must drop (or trim) the duplicated
# segments at chunk boundaries.
_OVERLAP_EPSILON_S = 0.25


def _merge_results(
    results: list[tuple[float, TranscriptionResult]],
    total_duration: float,
) -> TranscriptionResult:
    """Offset + sort chunk results into one continuous transcription.

    Segments from the overlapping tail of one chunk and the head of the
    next are deduplicated: a segment fully contained in the previously
    kept segment is dropped, and a segment that only partially overlaps
    is trimmed to start where the previous one ended (so no speech is
    lost). Word-level data is carried through when present.
    """
    merged: list[TranscriptSegmentResult] = []
    language: str | None = None
    for offset, result in sorted(results, key=lambda r: r[0]):
        if language is None and result.language:
            language = result.language
        for seg in result.segments:
            merged.append(
                TranscriptSegmentResult(
                    start=offset + seg.start,
                    end=offset + seg.end,
                    text=seg.text,
                    confidence=seg.confidence,
                    words=seg.words,
                )
            )
    merged.sort(key=lambda s: s.start)

    deduped: list[TranscriptSegmentResult] = []
    for seg in merged:
        if deduped and seg.start < deduped[-1].end - _OVERLAP_EPSILON_S:
            prev = deduped[-1]
            if seg.end <= prev.end + _OVERLAP_EPSILON_S:
                # Fully contained in the previous segment. Only drop it
                # when it is the SAME words re-transcribed by the
                # overlapping chunk tail; if the text differs it is real
                # speech the other chunk heard differently, so keep it
                # rather than losing content.
                if _same_boundary_text(seg.text, prev.text):
                    continue
                deduped.append(seg)
                continue
            # Partial overlap: trim this segment to start where the
            # previous one ended (keep the non-duplicated tail).
            seg = TranscriptSegmentResult(
                start=prev.end,
                end=seg.end,
                text=seg.text,
                confidence=seg.confidence,
                words=seg.words,
            )
        deduped.append(seg)

    return TranscriptionResult(
        language=language or "en",
        duration=total_duration,
        segments=deduped,
    )


# ---------------------------------------------------------------------------
# Local engine: single instance
# ---------------------------------------------------------------------------


def _transcribe_local_single(
    audio_path: Path, model_name: str, device: str, settings,
) -> TranscriptionResult:
    try:
        from faster_whisper import WhisperModel  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise WhisperUnavailableError("faster-whisper is not installed") from exc

    try:
        model = _get_whisper_model(
            model_name,
            device,
            settings.whisper_compute_type,
            settings.whisper_cpu_threads,
            settings.whisper_local_files_only,
        )
        # The cached instance is shared across concurrent pipeline tasks, and
        # CTranslate2 transcribe is not thread-safe. Hold the model lock for
        # the duration of the call so simultaneous uploads serialize here
        # instead of corrupting the model and failing the newer meeting. The
        # parallel-chunk path builds its OWN instance and never calls this.
        with _whisper_model_lock:
            return _transcribe_model(model, audio_path, _transcribe_kwargs(settings))
    except WhisperUnavailableError:
        raise
    except Exception as exc:
        raise TranscribeError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Local engine: parallel chunks (one model instance per worker)
# ---------------------------------------------------------------------------


def _auto_workers(settings) -> int:
    """Number of parallel transcription workers (0 = auto).

    Explicit values are capped at the core count so an over-zealous
    ``TRANSCRIPTION_WORKERS`` cannot oversubscribe the machine with a
    model instance per worker.
    """
    cores = os.cpu_count() or 4
    if settings.transcription_workers and settings.transcription_workers > 0:
        return max(1, min(settings.transcription_workers, max(1, cores)))
    return max(1, min(4, cores // 2))


def _transcribe_chunk_worker(
    chunk_path: str,
    offset: float,
    model_name: str,
    device: str,
    compute_type: str,
    cpu_threads: int,
    transcribe_kwargs: dict,
    local_files_only: bool,
) -> tuple[float, TranscriptionResult]:
    """Transcribe one chunk with its own model instance.

    Deliberately bypasses the module-level model cache: CTranslate2
    models are not safe for concurrent ``transcribe`` calls, and the
    parallel workers each need their own instance. ``cpu_threads`` is
    capped per worker so the total thread count matches the machine.
    """
    try:
        model = _build_whisper_model(
            model_name, device, compute_type, cpu_threads, local_files_only
        )
        return offset, _transcribe_model(model, Path(chunk_path), transcribe_kwargs)
    except Exception as exc:  # noqa: BLE001 - surface as a transcription error
        raise TranscribeError(str(exc)) from exc


def _transcribe_local_parallel(
    audio_path: Path, model_name: str, device: str, settings, workers: int,
) -> TranscriptionResult:
    duration = _audio_duration(audio_path)
    if duration is None or duration <= 0:
        return _transcribe_local_single(audio_path, model_name, device, settings)

    tmp_dir = Path(tempfile.mkdtemp(prefix="ama-transcribe-"))
    try:
        chunks = _split_audio(audio_path, tmp_dir, duration / workers, "wav")
        if len(chunks) != workers:
            # ffmpeg unavailable or a chunk failed — degrade gracefully.
            logger.warning(
                "transcribe.parallel_split_failed",
                extra={"chunks": len(chunks), "workers": workers},
            )
            return _transcribe_local_single(audio_path, model_name, device, settings)

        total_threads = settings.whisper_cpu_threads or os.cpu_count() or 8
        per_worker = max(1, total_threads // workers)
        transcribe_kwargs = _transcribe_kwargs(settings)
        local_only = settings.whisper_local_files_only

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _transcribe_chunk_worker,
                    str(chunk_path),
                    offset,
                    model_name,
                    device,
                    settings.whisper_compute_type,
                    per_worker,
                    transcribe_kwargs,
                    local_only,
                )
                for chunk_path, offset in chunks
            ]
            results: list[tuple[float, TranscriptionResult]] = []
            for future in futures:
                results.append(future.result())

        return _merge_results(results, duration)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Groq cloud engine (optional)
# ---------------------------------------------------------------------------


def _groq_transcribe_chunk(
    chunk_path: Path,
    offset: float,
    settings,
) -> tuple[float, str | None, list[TranscriptSegmentResult]]:
    import httpx

    content = chunk_path.read_bytes()
    if len(content) > settings.groq_max_bytes_per_request:
        raise GroqTranscriptionError(
            f"chunk {chunk_path.name} is {len(content)} bytes, above the "
            f"{settings.groq_max_bytes_per_request} byte cap"
        )

    url = f"{settings.groq_base_url.rstrip('/')}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {settings.groq_api_key}"}
    data = [
        ("model", settings.groq_model),
        ("response_format", "verbose_json"),
        ("timestamp_granularities[]", "segment"),
    ]
    # Pin the language server-side too (see config.whisper_language):
    # Groq's Whisper otherwise auto-detects and can hallucinate
    # non-English scripts on quiet/noisy chunks.
    if getattr(settings, "whisper_language", ""):
        data.append(("language", settings.whisper_language))
    files = {"file": (chunk_path.name, content, "audio/flac")}

    try:
        response = httpx.post(url, headers=headers, data=data, files=files, timeout=300.0)
    except Exception as exc:  # noqa: BLE001 - any transport error -> fallback
        raise GroqTranscriptionError(f"Groq request failed: {exc}") from exc

    if response.status_code != 200:
        raise GroqTranscriptionError(
            f"Groq returned HTTP {response.status_code}: {response.text[:200]}"
        )

    payload = response.json()
    segments: list[TranscriptSegmentResult] = []
    for raw in payload.get("segments", []):
        try:
            start = float(raw["start"])
            end = float(raw["end"])
        except (KeyError, TypeError, ValueError):
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        segments.append(
            TranscriptSegmentResult(start=start, end=end, text=text, confidence=None)
        )
    return offset, payload.get("language"), segments


def _transcribe_groq(audio_path: Path, settings) -> TranscriptionResult:
    """Transcribe via Groq's Whisper endpoint (chunked to fit request caps)."""
    duration = _audio_duration(audio_path)
    chunk_seconds = float(settings.groq_chunk_minutes * 60)

    tmp_dir = Path(tempfile.mkdtemp(prefix="ama-groq-"))
    try:
        if duration is not None and duration > chunk_seconds:
            chunks = _split_audio(audio_path, tmp_dir, chunk_seconds, "flac")
        else:
            chunks = [(audio_path, 0.0)]

        if not chunks:
            raise GroqTranscriptionError("ffmpeg chunking failed")

        max_parallel = max(1, settings.groq_max_parallel_requests)
        ordered: list[tuple[float, str | None, list[TranscriptSegmentResult]]] = []
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futures = [
                pool.submit(_groq_transcribe_chunk, chunk_path, offset, settings)
                for chunk_path, offset in chunks
            ]
            for future in futures:
                ordered.append(future.result())

        merged: list[TranscriptSegmentResult] = []
        language: str | None = None
        for offset, lang, segs in sorted(ordered, key=lambda r: r[0]):
            if language is None and lang:
                language = str(lang)
            for seg in segs:
                merged.append(
                    TranscriptSegmentResult(
                        start=offset + seg.start,
                        end=offset + seg.end,
                        text=seg.text,
                        confidence=None,
                    )
                )
        merged.sort(key=lambda s: s.start)
        return TranscriptionResult(
            language=language or "en",
            duration=duration or (merged[-1].end if merged else 0.0),
            segments=merged,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def transcribe_file(
    audio_path: Path,
    model_name: str | None = None,
    device: str | None = None,
) -> TranscriptionResult:
    """Transcribe an audio file, picking the fastest available engine.

    Priority:
    1. Groq cloud transcription (when ``GROQ_API_KEY`` is configured).
    2. Parallel local faster-whisper (long audio on multi-core machines).
    3. Single-instance local faster-whisper (short audio / fallback).

    The Groq and parallel paths degrade to the next engine on any
    failure, so transcription always succeeds when faster-whisper is
    installed.
    """
    from app.config import get_settings

    settings = get_settings()
    model_name = model_name or settings.whisper_model
    device = device or settings.whisper_device

    if settings.groq_api_key:
        try:
            result = _transcribe_groq(Path(audio_path), settings)
            logger.info(
                "transcribe.groq",
                extra={"segments": len(result.segments), "language": result.language},
            )
            return result
        except GroqTranscriptionError as exc:
            logger.warning(
                "transcribe.groq_fallback",
                extra={"error": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001 - never let Groq block the pipeline
            logger.warning(
                "transcribe.groq_unexpected_fallback",
                extra={"error": f"{exc.__class__.__name__}: {exc}"},
            )

    try:
        from faster_whisper import WhisperModel  # noqa: F401
    except Exception as exc:  # pragma: no cover
        raise WhisperUnavailableError("faster-whisper is not installed") from exc

    path = Path(audio_path)
    workers = _auto_workers(settings)
    duration = _audio_duration(path)
    if (
        workers > 1
        and duration is not None
        and duration >= settings.transcription_parallel_min_seconds
    ):
        try:
            return _transcribe_local_parallel(path, model_name, device, settings, workers)
        except Exception as exc:  # noqa: BLE001 - fall back to single instance
            logger.warning(
                "transcribe.parallel_fallback",
                extra={"error": f"{exc.__class__.__name__}: {exc}"},
            )
    return _transcribe_local_single(path, model_name, device, settings)
