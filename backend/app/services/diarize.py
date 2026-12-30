"""Speaker diarization via pyannote.audio (pyannote/speaker-diarization-3.1).

Public surface
--------------
- :class:`DiarizationSegment` — a single ``(start, end, speaker_label)`` turn.
- :class:`DiarizationResult` — the full list of diarization segments.
- :func:`diarization_is_available` — cheap availability probe (HF token +
  pyannote importable).
- :func:`diarize_file` — run the pyannote pipeline on a WAV and return
  the labeled segments.
- :func:`assign_speaker` — map a transcript segment to the diarized
  speaker label with the largest temporal overlap.

Performance notes (why this module caches)
------------------------------------------
pyannote 3.1 diarization is CPU-heavy (segmentation + a WavLM-based
speaker-embedding model + clustering) and, with default settings, runs
at roughly 0.3–0.4x realtime on a CPU-only box (a 12-minute meeting
takes 30–45 minutes). Three cheap, safe levers are applied here:

1. **Pipeline reuse.** ``Pipeline.from_pretrained`` is called once per
   process (module-level cache keyed by HF token) instead of on every
   meeting, saving the ~5s load + HF hub validation per call.
2. **Torch threads.** torch defaults to half the logical cores on
   Windows; we raise intra-op parallelism to the full core count
   (``DIARIZATION_NUM_THREADS``, default 0 = all cores). This also
   speeds up sentence-transformers, which shares torch.
3. **Explicit device.** ``DIARIZATION_DEVICE`` (auto/cpu/cuda) pins the
   compute device so auto-detection never surprises us.

Callers (the pipeline) run ``diarize_file`` inside ``asyncio.to_thread``
in parallel with transcription. Diarization calls are serialized on a
module-level lock: pyannote Inference is not thread-safe, and since
diarization is the CPU bottleneck, one meeting at a time using all cores
finishes each meeting faster than two meetings interleaving. If
concurrent uploads become a priority, a small pool of token-keyed
pipelines is the escape hatch (at the memory cost of N loaded WavLM
models).
"""

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.services.transcribe import TranscriptSegmentResult

logger = logging.getLogger("ama.diarize")

# Module-level cache of the instantiated pyannote pipeline, keyed by HF
# token. Building it costs seconds + downloads the weights; reuse it.
_PIPELINE_CACHE: dict[str, object] = {}
_PIPELINE_BUILD_LOCK = threading.Lock()
# pyannote Inference objects are not safe for concurrent ``__call__``
# from multiple threads; serialize runs (diarization is already the
# bottleneck, so one meeting at a time with all cores is fastest anyway).
_PIPELINE_RUN_LOCK = threading.Lock()

_THREADS_CONFIGURED = False
_THREADS_CONFIGURED_LOCK = threading.Lock()


def memory_diagnostics() -> dict[str, float | None]:
    """Best-effort memory snapshot (system RAM + this process's RSS).

    Uses ``ctypes`` on Windows so no third-party dependency is required
    (``psutil`` is not installed in this project). Returns ``None`` for
    any value the current platform cannot probe. Used to capture the
    machine state around diarization so a memory failure is diagnosable
    from the logs instead of just showing a generic "failed" message.
    """
    info: dict[str, float | None] = {
        "system_total_gb": None,
        "system_available_gb": None,
        "system_used_pct": None,
        "process_rss_mb": None,
    }
    try:
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            info["system_total_gb"] = round(float(mem.ullTotalPhys) / (1024**3), 2)
            info["system_available_gb"] = round(float(mem.ullAvailPhys) / (1024**3), 2)
            info["system_used_pct"] = round(float(mem.dwMemoryLoad), 1)
    except Exception:  # noqa: BLE001 - best-effort probe
        pass

    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        # 64-bit HANDLEs truncate if ctypes infers ``c_int``, so declare
        # the signatures explicitly before calling.
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        handle = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            info["process_rss_mb"] = round(float(pmc.WorkingSetSize) / (1024**2), 1)
    except Exception:  # noqa: BLE001 - best-effort probe
        pass
    return info


def _log_memory(stage: str) -> dict[str, float | None]:
    """Log a memory snapshot under a stable stage key and return it."""
    mem = memory_diagnostics()
    logger.info("diarize.memory", extra={"stage": stage, **mem})
    return mem


def _physical_cores() -> int:
    """Physical core count (logical cores / 2 on hyperthreaded machines)."""
    try:
        import os

        return max(1, (os.cpu_count() or 2) // 2)
    except Exception:  # noqa: BLE001 - best-effort
        return 1


@dataclass
class DiarizationSegment:
    start: float
    end: float
    speaker_label: str


@dataclass
class DiarizationResult:
    segments: list[DiarizationSegment]


@dataclass
class SpeakerSegment:
    """One transcript row with its speaker label resolved.

    Produced by :func:`split_segments_by_speaker` — a whisper segment
    that spans several speakers is split into one ``SpeakerSegment``
    per speaker, so the stored transcript has a Teams-like granularity
    (speaker changes become new rows).
    """

    speaker_label: str
    start: float
    end: float
    text: str
    confidence: float | None = None


class DiarizationUnavailableError(RuntimeError):
    pass


def diarization_is_available(hf_token: str | None = None) -> bool:
    if not hf_token:
        return False
    try:
        import pyannote.audio  # noqa: F401

        return True
    except Exception:
        return False


def _configure_torch_threads() -> None:
    """Raise torch intra-op parallelism once per process.

    torch defaults to half the logical cores (Windows), which makes the
    CPU-only pyannote embedding model run slower than it needs to. We
    bump it to ``settings.diarization_num_threads`` or all cores. The
    setting is process-global, so it is applied exactly once.
    """
    global _THREADS_CONFIGURED
    if _THREADS_CONFIGURED:
        return
    with _THREADS_CONFIGURED_LOCK:
        if _THREADS_CONFIGURED:
            return
        _THREADS_CONFIGURED = True
        try:
            import os

            import torch

            from app.config import get_settings

            requested = get_settings().diarization_num_threads
            # Default to PHYSICAL cores, not logical: every MKL/OpenMP
            # thread allocates its own scratch buffers, so over-subscribing
            # the 4 physical cores on an 8-thread hyperthreaded machine
            # inflates diarization peak RAM (a real contributor to the
            # ``mkl_malloc: failed to allocate memory`` failure on 8GB
            # machines) without adding real parallelism.
            n = requested if requested and requested > 0 else _physical_cores()
            # Best-effort OpenMP/MKL thread env so libraries that consult
            # these (instead of torch's own setting) use the same bound.
            for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS"):
                try:
                    if not os.environ.get(var):
                        os.environ[var] = str(n)
                except Exception:  # noqa: BLE001 - best-effort
                    pass
            if torch.get_num_threads() != n:
                torch.set_num_threads(n)
                logger.info(
                    "diarize.torch_threads", extra={"threads": n, "requested": requested}
                )
        except Exception:  # pragma: no cover - best-effort tuning
            logger.warning("diarize.torch_threads_failed", exc_info=True)


def _get_pipeline(hf_token: str) -> Any:
    """Return the process-wide pyannote pipeline, building it once."""
    _configure_torch_threads()
    cached = _PIPELINE_CACHE.get(hf_token)
    if cached is not None:
        return cached
    with _PIPELINE_BUILD_LOCK:
        cached = _PIPELINE_CACHE.get(hf_token)
        if cached is not None:
            return cached
        try:
            from pyannote.audio import Pipeline  # type: ignore
        except Exception as exc:  # pragma: no cover
            raise DiarizationUnavailableError(
                "pyannote.audio is not installed"
            ) from exc

        # Load the configured pipeline (community-1 by default), with an
        # automatic fallback to the older 3.1 checkpoint when the primary
        # one can't be loaded (offline + not cached, or pyannote too old).
        candidates: list[str] = []
        try:
            from app.config import get_settings

            configured = get_settings().diarization_pipeline
            if configured:
                candidates.append(configured)
        except Exception:  # noqa: BLE001 - settings always available in app
            pass
        for legacy in ("pyannote/speaker-diarization-3.1",):
            if legacy not in candidates:
                candidates.append(legacy)

        pipeline = None
        last_exc: Exception | None = None
        for name in candidates:
            try:
                # Prefer the local HuggingFace cache so a flaky network
                # never blocks real diarization once models are
                # downloaded; fall back to a normal online download.
                try:
                    pipeline = Pipeline.from_pretrained(
                        name,
                        token=hf_token,
                        local_files_only=True,
                    )
                except Exception:
                    logger.info(
                        "diarize.pipeline_cache_miss",
                        extra={"pipeline": name, "token_set": bool(hf_token)},
                    )
                    pipeline = Pipeline.from_pretrained(
                        name,
                        token=hf_token,
                    )
                logger.info(
                    "diarize.pipeline_loaded",
                    extra={"pipeline": name, "token_set": bool(hf_token)},
                )
                break
            except Exception as exc:  # noqa: BLE001 - try next candidate
                last_exc = exc
                logger.warning(
                    "diarize.pipeline_load_failed",
                    extra={"pipeline": name},
                    exc_info=True,
                )
        if pipeline is None:
            raise DiarizationUnavailableError(
                f"Failed to load diarization pipeline: {last_exc}"
            )

        # Exclude overlapping regions from speaker-embedding extraction.
        # Overlapped speech mixes multiple voices into one embedding,
        # which drags centroids together and is a major cause of similar
        # speakers being merged. All recent pipelines expose this flag.
        try:
            if getattr(pipeline, "embedding_exclude_overlap", None) is False:
                pipeline.embedding_exclude_overlap = True
                logger.info("diarize.exclude_overlap_enabled")
        except Exception:  # noqa: BLE001 - best-effort tuning
            logger.warning("diarize.exclude_overlap_failed", exc_info=True)

        try:
            from app.config import get_settings

            device = get_settings().diarization_device.lower()
            if device == "cpu" or device == "cuda":
                import torch

                pipeline.to(torch.device(device))
                logger.info("diarize.device", extra={"device": device})
        except Exception:  # pragma: no cover - best-effort device pinning
            logger.warning("diarize.device_failed", exc_info=True)

        # Lower the clustering distance threshold when configured. The
        # model's bundled hyperparameters (~0.72 threshold for the 3.1
        # config) merge acoustically similar meeting voices into one
        # cluster (under-counting speakers); a lower threshold lets each
        # distinct voice form its own cluster. Hyperparameters MUST go
        # through ``pipeline.instantiate`` — ``klustering`` is just the
        # clustering-class name string, so direct attribute assignment
        # would silently do nothing.
        try:
            import inspect

            from app.config import get_settings

            thr = get_settings().diarization_cluster_threshold
            if thr:
                # Start from the pipeline's own defaults so EVERY
                # sub-pipeline gets instantiated (a partial dict would
                # leave ``pipeline.instantiated`` False and make the next
                # ``__call__`` fall back to incompatible defaults).
                defaults = dict(pipeline.default_parameters())
                # Sanitize every sub-pipeline's default params against
                # its constructor signature (the 3.1 config carries
                # stale keys on some pyannote versions).
                for name, value in list(defaults.items()):
                    sub = getattr(pipeline, "_pipelines", {}).get(name)
                    if (
                        isinstance(value, dict)
                        and sub is not None
                        and name != "clustering"
                    ):
                        sub_valid = set(
                            inspect.signature(type(sub).__init__).parameters
                        ) - {"self"}
                        defaults[name] = {
                            k: v for k, v in value.items() if k in sub_valid
                        }
                # Valid clustering keys, per the instantiated class —
                # differs between 3.1 (AgglomerativeClustering) and the
                # newer community-1 pipeline (VBxClustering), so validate
                # before adding.
                clus_obj = getattr(pipeline, "_pipelines", {}).get("clustering")
                valid: set[str] | None = None
                clus_class = type(clus_obj).__name__ if clus_obj else ""
                if clus_obj is not None:
                    valid = set(
                        inspect.signature(type(clus_obj).__init__).parameters
                    ) - {"self"}
                # The threshold/min-cluster-size tuning below is
                # calibrated for AgglomerativeClustering, where a LOWER
                # threshold splits more. VBxClustering (community-1)
                # behaves differently and is best left at its own tuned
                # defaults — skip the overrides for it.
                if "Agglomerative" in clus_class or clus_class == "":
                    # Drop legacy keys (e.g. VBx ``Fa``/``Fb``) that this
                    # clustering class does not accept.
                    clustering = dict(defaults.get("clustering") or {})
                    if valid is not None:
                        clustering = {
                            k: v for k, v in clustering.items() if k in valid
                        }
                    wanted = {"threshold": float(thr)}
                    mcs = get_settings().diarization_min_cluster_size
                    if mcs and mcs > 0:
                        # Only override when explicitly configured; the
                        # model's own min_cluster_size is the reliable
                        # default for multi-speaker meeting audio.
                        wanted["min_cluster_size"] = int(mcs)
                    if "method" in (valid or ()) or "method" in clustering:
                        wanted.setdefault("method", "average")
                    for key, value in wanted.items():
                        if valid is None or key in valid or key in clustering:
                            clustering[key] = value
                    defaults["clustering"] = clustering
                    pipeline.instantiate(defaults)
                    logger.info(
                        "diarize.cluster_threshold",
                        extra={"threshold": thr, "params": clustering},
                    )
                else:
                    logger.info(
                        "diarize.cluster_overrides_skipped",
                        extra={"clustering": clus_class},
                    )
        except Exception:  # noqa: BLE001 - best-effort tuning
            logger.warning("diarize.cluster_threshold_failed", exc_info=True)

        _PIPELINE_CACHE[hf_token] = pipeline
        _log_memory("after_model_load")
        return pipeline


# Same-speaker turns separated by at most this gap are merged (pyannote
# often fragments one turn over a VAD silence).
_GAP_MERGE_S = 0.5
# A turn shorter than this, sandwiched between turns of the SAME other
# speaker, is treated as a mis-detection flicker and absorbed.
_FLICKER_MAX_S = 0.4


def _merge_same_speaker_gaps(
    segments: list[DiarizationSegment],
) -> list[DiarizationSegment]:
    """Join adjacent turns of the same speaker separated by a small gap."""
    if not segments:
        return segments
    merged: list[DiarizationSegment] = []
    for seg in segments:
        if (
            merged
            and seg.speaker_label == merged[-1].speaker_label
            and seg.start - merged[-1].end <= _GAP_MERGE_S
        ):
            merged[-1] = DiarizationSegment(
                start=merged[-1].start,
                end=max(merged[-1].end, seg.end),
                speaker_label=seg.speaker_label,
            )
        else:
            merged.append(seg)
    return merged


def _smooth_diarization(
    segments: list[DiarizationSegment],
) -> list[DiarizationSegment]:
    """Post-process raw pyannote turns into stable speaker turns.

    pyannote 3.1 (especially on CPU / noisier audio) fragments a single
    speaker turn into several short turns over VAD silences, and can
    emit brief flickers of one speaker inside another speaker's long
    turn. Two cheap, safe cleanups:

    1. **Merge same-speaker gaps.** Adjacent turns of the same speaker
       separated by ``<= 0.5s`` are joined, so a turn split over a tiny
       silence stops showing up as two alternating labels.
    2. **Absorb flicker.** A very short turn (``<= 0.4s``) sandwiched
       between turns of the *same other* speaker is absorbed into the
       closer neighbor, so a 0.2s blip of ``SPEAKER_02`` inside
       ``SPEAKER_01``'s minute-long turn no longer splits the transcript
       into alternating labels.

    The thresholds are deliberately small, so genuine fast turn-taking
    (people interrupting each other) is never collapsed. A final
    same-speaker merge pass runs afterwards so a turn that absorbed a
    flicker re-joins the following turn of the same speaker.
    """
    if not segments:
        return segments

    merged = _merge_same_speaker_gaps(segments)
    if len(merged) < 3:
        return merged

    # Absorb short flickers into the closer same-speaker neighbor.
    out: list[DiarizationSegment] = []
    i = 0
    n = len(merged)
    while i < n:
        seg = merged[i]
        if 0 < i < n - 1:
            prev = merged[i - 1]
            nxt = merged[i + 1]
            if (
                seg.end - seg.start <= _FLICKER_MAX_S
                and prev.speaker_label == nxt.speaker_label
                and seg.speaker_label != prev.speaker_label
            ):
                if seg.start - prev.end <= nxt.start - seg.end:
                    # Absorb into the earlier turn (extend it to cover
                    # the blip; any following same-speaker turn is
                    # re-joined by the final merge pass).
                    out[-1] = DiarizationSegment(
                        start=prev.start,
                        end=max(prev.end, seg.end),
                        speaker_label=prev.speaker_label,
                    )
                else:
                    # Absorb into the following turn (extend it backward
                    # over the blip; it is processed next iteration).
                    merged[i + 1] = DiarizationSegment(
                        start=min(seg.start, nxt.start),
                        end=nxt.end,
                        speaker_label=nxt.speaker_label,
                    )
                i += 1
                continue
        out.append(seg)
        i += 1
    return _merge_same_speaker_gaps(out)


def _diarization_speaker_kwargs(settings) -> dict:
    """Build the speaker-count kwargs for the pipeline call.

    ``DIARIZATION_MIN_SPEAKERS`` / ``DIARIZATION_MAX_SPEAKERS`` bound
    pyannote's clustering so acoustically similar speakers are not
    merged (the cause of "6 speakers present, 5 detected"). A value of
    0 disables that particular bound.
    """
    kwargs: dict = {}
    try:
        if settings.diarization_min_speakers > 0:
            kwargs["min_speakers"] = int(settings.diarization_min_speakers)
        if settings.diarization_max_speakers > 0:
            kwargs["max_speakers"] = int(settings.diarization_max_speakers)
    except AttributeError:  # pragma: no cover - defensive
        pass
    return kwargs


def diarize_file(audio_path: Path, hf_token: str) -> DiarizationResult:
    pipeline: Any = _get_pipeline(hf_token)
    _log_memory("before_inference")

    from app.config import get_settings

    speaker_kwargs = _diarization_speaker_kwargs(get_settings())

    try:
        with _PIPELINE_RUN_LOCK:
            from app.services.audio_decode import diarization_input

            # Avoid the optional TorchCodec DLLs when opening audio on Windows.
            diarization_output = pipeline(diarization_input(audio_path), **speaker_kwargs)
    except Exception as exc:
        # Surface the REAL underlying error (e.g. ``mkl_malloc: failed to
        # allocate memory`` from numpy/torch) together with the machine's
        # memory state so the caller can log a diagnosable failure instead
        # of a generic "diarization failed".
        mem = _log_memory("at_failure")
        detail = f"{exc.__class__.__name__}: {exc}"
        raise DiarizationUnavailableError(
            f"Diarization failed: {detail}; memory={mem}"
        ) from exc
    _log_memory("after_inference")

    diarization = _extract_diarization_annotation(diarization_output)

    segments: list[DiarizationSegment] = []
    for turn, _, speaker in diarization.itertracks(yield_label=True):
        segments.append(
            DiarizationSegment(
                start=float(turn.start),
                end=float(turn.end),
                speaker_label=str(speaker),
            )
        )
    result = DiarizationResult(segments=_smooth_diarization(segments))
    logger.info(
        "diarize.done",
        extra={
            "distinct_speakers": len(
                {s.speaker_label for s in result.segments}
            ),
            "turns": len(result.segments),
            "speaker_kwargs": speaker_kwargs,
        },
    )
    return result


def _extract_diarization_annotation(output) -> object:
    """Extract the speaker-diarization ``Annotation`` from a pyannote result.

    pyannote.audio 3.x returned a plain ``Annotation`` directly. Since
    3.1/4.x the pipeline returns a ``DiarizeOutput`` wrapper object whose
    annotation lives under ``speaker_diarization`` (or the non-overlapping
    ``exclusive_speaker_diarization`` variant). The pipeline may also run
    in "legacy" mode and return the ``Annotation`` itself.

    We probe every known container attribute and return the first object
    that exposes ``itertracks`` (the ``Annotation`` API), falling back to
    the raw output when it already is an ``Annotation``. If nothing looks
    like an ``Annotation`` we raise a clear error instead of crashing the
    pipeline with an ``AttributeError``.
    """
    # Fast path: the output already is an Annotation (legacy mode / 3.x).
    if hasattr(output, "itertracks"):
        return output

    for attr in (
        "speaker_diarization",
        "exclusive_speaker_diarization",
        "speakers_diarization",
    ):
        candidate = getattr(output, attr, None)
        if candidate is not None and hasattr(candidate, "itertracks"):
            return candidate

    raise DiarizationUnavailableError(
        "Unrecognized diarization output type: "
        f"{type(output).__name__} (no Annotation found)"
    )


def assign_speaker(
    seg_start: float,
    seg_end: float,
    diar_segments: list[DiarizationSegment],
) -> str:
    """Map a transcript segment to the diarized speaker with the largest
    temporal overlap.

    When the segment overlaps no diarized turn at all (whisper heard
    speech inside a gap pyannote's VAD ignored), the old code returned a
    hardcoded ``SPEAKER_00`` — mislabeling every such segment as the
    first speaker. We instead fall back to the *temporally nearest* turn
    so the label follows the surrounding conversation.
    """
    if not diar_segments:
        return "SPEAKER_00"
    best_label = "SPEAKER_00"
    best_overlap = 0.0
    for d in diar_segments:
        overlap = max(0.0, min(seg_end, d.end) - max(seg_start, d.start))
        if overlap > best_overlap:
            best_overlap = overlap
            best_label = d.speaker_label
    if best_overlap > 0.0:
        return best_label

    seg_mid = (seg_start + seg_end) / 2.0
    nearest = min(
        diar_segments,
        key=lambda d: abs((d.start + d.end) / 2.0 - seg_mid),
    )
    return nearest.speaker_label


# Consecutive same-speaker rows closer than this are joined into a single
# transcript row (Teams-style continuity). 0.3s was too tight: Whisper
# (with VAD + condition_on_previous_text) emits many short segments per
# continuous monologue separated by pauses of ~0.3-0.9s, so one person's
# speech was fragmented into many rows. Merging only ever joins rows whose
# speaker label is IDENTICAL, so a real speaker change (different label)
# is never merged away; a long pause (>threshold) also keeps turns apart.
_SAME_SPEAKER_MERGE_S = 0.9
# A word-level speaker group shorter than this, sandwiched between groups
# of the SAME other speaker, is treated as diarization flicker and
# absorbed into the closer neighbor (mirrors the segment-level
# ``_FLICKER_MAX_S`` policy in ``_smooth_diarization``).
_WORD_GROUP_FLICKER_S = 0.4


def _smooth_word_speakers(
    words: list, labels: list[str],
) -> list[str]:
    """Smooth per-word speaker labels with a 3-word majority vote.

    A single word whose assigned speaker differs from BOTH neighbors
    (which agree) is almost always a diarization flicker, not a real
    turn — absorbing it prevents one-word rows inside another speaker's
    utterance. Longer alternations (real back-and-forth) are untouched.
    """
    out = list(labels)
    for i in range(1, len(labels) - 1):
        if (
            labels[i] != labels[i - 1]
            and labels[i] != labels[i + 1]
            and labels[i - 1] == labels[i + 1]
        ):
            out[i] = labels[i - 1]
    return out


def _absorb_word_group_flickers(
    segments: list[SpeakerSegment],
) -> list[SpeakerSegment]:
    """Absorb very short word-level speaker groups into the surrounding
    same-speaker groups (mirrors the segment-level flicker pass)."""
    if len(segments) < 3:
        return segments
    out: list[SpeakerSegment] = []
    i = 0
    n = len(segments)
    while i < n:
        seg = segments[i]
        if 0 < i < n - 1:
            prev = segments[i - 1]
            nxt = segments[i + 1]
            if (
                seg.end - seg.start <= _WORD_GROUP_FLICKER_S
                and prev.speaker_label == nxt.speaker_label
                and seg.speaker_label != prev.speaker_label
            ):
                # Absorb into the closer neighbor (extend it over the blip).
                if seg.start - prev.end <= nxt.start - seg.end:
                    out[-1] = SpeakerSegment(
                        speaker_label=prev.speaker_label,
                        start=prev.start,
                        end=max(prev.end, seg.end),
                        text=f"{prev.text} {seg.text}".strip(),
                        confidence=prev.confidence,
                    )
                else:
                    segments[i + 1] = SpeakerSegment(
                        speaker_label=nxt.speaker_label,
                        start=min(seg.start, nxt.start),
                        end=nxt.end,
                        text=f"{seg.text} {nxt.text}".strip(),
                        confidence=nxt.confidence,
                    )
                i += 1
                continue
        out.append(seg)
        i += 1
    return out


def _assign_word_speaker(
    word_start: float,
    word_end: float,
    diar_segments: list[DiarizationSegment],
) -> str:
    """Assign a single word to the diarized speaker with the largest
    temporal overlap (nearest-turn fallback, same policy as
    :func:`assign_speaker` but at word granularity)."""
    if not diar_segments:
        return "SPEAKER_00"
    best_label = "SPEAKER_00"
    best_overlap = 0.0
    for d in diar_segments:
        overlap = max(0.0, min(word_end, d.end) - max(word_start, d.start))
        if overlap > best_overlap:
            best_overlap = overlap
            best_label = d.speaker_label
    if best_overlap > 0.0:
        return best_label

    word_mid = (word_start + word_end) / 2.0
    nearest = min(
        diar_segments,
        key=lambda d: abs((d.start + d.end) / 2.0 - word_mid),
    )
    return nearest.speaker_label


def split_segments_by_speaker(
    segments: list[TranscriptSegmentResult],
    diar_segments: list[DiarizationSegment],
) -> list[SpeakerSegment]:
    """Split transcript segments into per-speaker rows using word data.

    Whisper emits one segment per utterance; when two speakers trade
    turns inside it, the whole segment currently gets ONE speaker label.
    With word timestamps enabled every word carries its own time span, so
    this function assigns each word a speaker (max temporal overlap with
    the diarized turns) and breaks the segment wherever the speaker
    changes — producing the Teams-like transcript where a speaker change
    is a new row.

    Segments without word data fall through to whole-segment assignment
    (``assign_speaker``), so the function degrades gracefully when word
    timestamps are disabled.
    """
    out: list[SpeakerSegment] = []
    for seg in segments:
        words = getattr(seg, "words", None)
        if not words:
            out.append(
                SpeakerSegment(
                    speaker_label=assign_speaker(seg.start, seg.end, diar_segments),
                    start=seg.start,
                    end=seg.end,
                    text=seg.text,
                    confidence=seg.confidence,
                )
            )
            continue

        # Assign each word a speaker, then smooth single-word flips so a
        # pyannote flicker cannot chop an utterance into one-word rows.
        raw_labels = [
            _assign_word_speaker(float(w.start), float(w.end), diar_segments)
            for w in words
        ]
        labels = _smooth_word_speakers(words, raw_labels)

        # Group consecutive words by their (smoothed) speaker.
        groups: list[tuple[str, list]] = []
        for label, w in zip(labels, words, strict=True):
            if groups and groups[-1][0] == label:
                groups[-1][1].append(w)
            else:
                groups.append((label, [w]))

        for label, group in groups:
            text = "".join(w.text for w in group).strip()
            if not text:
                continue
            # Guard against zero-duration rows (faster-whisper can emit a
            # word whose start == end); clamp to a minimal span so the
            # stored timestamps are always well-formed.
            start = float(group[0].start)
            end = max(float(group[-1].end), start + 0.05)
            out.append(
                SpeakerSegment(
                    speaker_label=label,
                    start=start,
                    end=end,
                    text=text,
                    confidence=(
                        round(
                            sum(float(w.probability) for w in group) / len(group),
                            4,
                        )
                        if len(group)
                        else None
                    ),
                )
            )

    # Absorb short flicker groups into surrounding same-speaker groups,
    # then join consecutive same-speaker rows separated by a tiny gap so
    # a turn split over a breath does not produce two rows.
    out = _absorb_word_group_flickers(out)
    merged: list[SpeakerSegment] = []
    for seg in out:
        if (
            merged
            and seg.speaker_label == merged[-1].speaker_label
            and seg.start - merged[-1].end <= _SAME_SPEAKER_MERGE_S
        ):
            merged[-1] = SpeakerSegment(
                speaker_label=merged[-1].speaker_label,
                start=merged[-1].start,
                end=seg.end,
                text=f"{merged[-1].text} {seg.text}".strip(),
                confidence=merged[-1].confidence,
            )
        else:
            merged.append(seg)
    return merged
