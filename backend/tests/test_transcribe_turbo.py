"""Tests for the turbo transcription engines (transcribe.py rewrite).

Covers:
- Worker auto-sizing (``_auto_workers``).
- Chunk-result merging (``_merge_results`` offsets + sort).
- Confidence derivation from ``avg_logprob`` when word timestamps are off.
- ``transcribe_file`` dispatch: Groq-first, Groq-failure fallback,
  short-audio → single instance, long-audio → parallel.
- Groq chunk upload raising ``GroqTranscriptionError`` on HTTP errors
  (so the pipeline falls back to the local engine).
"""

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import get_settings
from app.services import transcribe as t


def _fake_result(duration: float = 100.0, n: int = 2) -> t.TranscriptionResult:
    return t.TranscriptionResult(
        language="en",
        duration=duration,
        segments=[
            t.TranscriptSegmentResult(
                start=i * 10.0,
                end=i * 10.0 + 5.0,
                text=f"seg{i}",
                confidence=0.9,
            )
            for i in range(n)
        ],
    )


def _with_env(monkeypatch, **kwargs):
    for key, value in kwargs.items():
        monkeypatch.setenv(key, str(value))
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# _auto_workers
# ---------------------------------------------------------------------------


def test_auto_workers_respects_explicit_setting(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=3)
    assert t._auto_workers(get_settings()) == 3


def test_auto_workers_default_is_capped_at_four(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=0)
    with patch.object(t.os, "cpu_count", return_value=16):
        assert t._auto_workers(get_settings()) == 4


def test_auto_workers_never_below_one(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=0)
    with patch.object(t.os, "cpu_count", return_value=1):
        assert t._auto_workers(get_settings()) == 1


# ---------------------------------------------------------------------------
# _merge_results
# ---------------------------------------------------------------------------


def test_merge_results_offsets_and_sorts_chunks():
    r1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[t.TranscriptSegmentResult(0.0, 5.0, "first", 0.9)],
    )
    r2 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[t.TranscriptSegmentResult(0.0, 5.0, "second", 0.8)],
    )
    merged = t._merge_results([(0.0, r1), (10.0, r2)], 20.0)
    assert merged.duration == 20.0
    assert [s.text for s in merged.segments] == ["first", "second"]
    assert [s.start for s in merged.segments] == [0.0, 10.0]


def test_merge_results_sorts_out_of_order_chunks():
    r1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[t.TranscriptSegmentResult(0.0, 5.0, "a", 0.9)],
    )
    r2 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[t.TranscriptSegmentResult(0.0, 5.0, "b", 0.9)],
    )
    merged = t._merge_results([(10.0, r2), (0.0, r1)], 20.0)
    assert [s.text for s in merged.segments] == ["a", "b"]


def test_merge_results_takes_first_language():
    r1 = t.TranscriptionResult(
        language="de", duration=5.0, segments=[],
    )
    r2 = t.TranscriptionResult(
        language="en", duration=5.0, segments=[],
    )
    merged = t._merge_results([(0.0, r1), (5.0, r2)], 10.0)
    assert merged.language == "de"


# ---------------------------------------------------------------------------
# _segment_confidence
# ---------------------------------------------------------------------------


def test_confidence_from_avg_logprob_without_word_timestamps():
    class FakeSeg:  # noqa: N801
        words = None
        avg_logprob = -0.3

    assert t._segment_confidence(FakeSeg()) == round(math.exp(-0.3), 4)


def test_confidence_none_when_no_logprob():
    class FakeSeg:  # noqa: N801
        words = None
        avg_logprob = None

    assert t._segment_confidence(FakeSeg()) is None


# ---------------------------------------------------------------------------
# transcribe_file dispatch
# ---------------------------------------------------------------------------


def test_transcribe_file_prefers_groq_when_configured(monkeypatch):
    _with_env(monkeypatch, GROQ_API_KEY="test-key")
    with patch.object(t, "_transcribe_groq", return_value=_fake_result()) as groq:
        result = t.transcribe_file(Path("x.wav"))
    groq.assert_called_once()
    assert result.duration == 100.0


def test_transcribe_file_falls_back_to_local_when_groq_fails(monkeypatch):
    _with_env(monkeypatch, GROQ_API_KEY="test-key")
    with patch.object(
        t, "_transcribe_groq", side_effect=t.GroqTranscriptionError("quota")
    ):
        with patch.object(
            t, "_transcribe_local_single", return_value=_fake_result(99.0)
        ) as single:
            result = t.transcribe_file(Path("x.wav"))
    single.assert_called_once()
    assert result.duration == 99.0


def test_transcribe_file_short_audio_uses_single_instance(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=4, TRANSCRIPTION_PARALLEL_MIN_SECONDS=180)
    with patch.object(t, "_audio_duration", return_value=30.0):
        with patch.object(t, "_transcribe_local_parallel", return_value=_fake_result(1.0)) as par:
            with patch.object(t, "_transcribe_local_single", return_value=_fake_result(2.0)) as single:
                result = t.transcribe_file(Path("x.wav"))
    assert result.duration == 2.0
    par.assert_not_called()
    single.assert_called_once()


def test_transcribe_file_long_audio_uses_parallel(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=4)
    with patch.object(t, "_audio_duration", return_value=600.0):
        with patch.object(t, "_transcribe_local_parallel", return_value=_fake_result(3.0)) as par:
            with patch.object(t, "_transcribe_local_single", return_value=_fake_result(4.0)):
                result = t.transcribe_file(Path("x.wav"))
    assert result.duration == 3.0
    par.assert_called_once()


def test_transcribe_file_parallel_failure_falls_back_to_single(monkeypatch):
    _with_env(monkeypatch, TRANSCRIPTION_WORKERS=4)
    with patch.object(t, "_audio_duration", return_value=600.0):
        with patch.object(t, "_transcribe_local_parallel", side_effect=RuntimeError("boom")):
            with patch.object(t, "_transcribe_local_single", return_value=_fake_result(5.0)) as single:
                result = t.transcribe_file(Path("x.wav"))
    assert result.duration == 5.0
    single.assert_called_once()


# ---------------------------------------------------------------------------
# Groq chunk upload
# ---------------------------------------------------------------------------


def test_groq_chunk_http_error_raises(monkeypatch, tmp_path):
    _with_env(monkeypatch, GROQ_API_KEY="test-key")
    chunk = tmp_path / "chunk.flac"
    chunk.write_bytes(b"fake-flac-bytes")

    class FakeResponse:  # noqa: N801
        status_code = 429
        text = "rate limited"

    with patch("httpx.post", return_value=FakeResponse()):
        with pytest.raises(t.GroqTranscriptionError):
            t._groq_transcribe_chunk(chunk, 0.0, get_settings())


def test_groq_chunk_oversized_raises(monkeypatch):
    _with_env(monkeypatch, GROQ_API_KEY="test-key", GROQ_MAX_BYTES_PER_REQUEST=10)
    chunk = Path("x.flac")
    with patch.object(Path, "read_bytes", return_value=b"0123456789abcdef"):
        with pytest.raises(t.GroqTranscriptionError):
            t._groq_transcribe_chunk(chunk, 0.0, get_settings())


def test_groq_chunk_success_parses_segments(monkeypatch, tmp_path):
    """A 200 ``verbose_json`` response is parsed into segments with the
    chunk offset applied."""
    _with_env(monkeypatch, GROQ_API_KEY="test-key")
    chunk = tmp_path / "chunk.flac"
    chunk.write_bytes(b"fake-flac-bytes")

    class FakeResponse:  # noqa: N801
        status_code = 200

        def json(self):
            return {
                "language": "en",
                "segments": [
                    {"start": 0.0, "end": 4.0, "text": " Hello world "},
                    {"start": 4.5, "end": 9.0, "text": "second turn"},
                    {"start": 9.5, "end": 10.0, "text": ""},  # empty -> skipped
                ],
            }

    with patch("httpx.post", return_value=FakeResponse()):
        offset, language, segments = t._groq_transcribe_chunk(chunk, 60.0, get_settings())
    # The offset is returned separately and applied by the caller's
    # merge step; the chunk itself carries raw timestamps.
    assert offset == 60.0
    assert language == "en"
    assert [s.text for s in segments] == ["Hello world", "second turn"]
    assert [s.start for s in segments] == [0.0, 4.5]
    assert all(s.confidence is None for s in segments)


# ---------------------------------------------------------------------------
# _merge_results boundary dedupe
# ---------------------------------------------------------------------------


def _seg(start: float, end: float, text: str) -> t.TranscriptSegmentResult:
    return t.TranscriptSegmentResult(start=start, end=end, text=text, confidence=0.9)


def test_merge_results_drops_duplicate_boundary_segments():
    """A chunk tail that fully overlaps the next chunk's head must not
    duplicate words in the merged transcript."""
    chunk0 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 9.5, "hello"), _seg(9.5, 10.5, "there")],
    )
    chunk1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 0.4, "there"), _seg(0.4, 5.0, "world")],
    )
    merged = t._merge_results([(0.0, chunk0), (10.0, chunk1)], 20.0)
    texts = [s.text for s in merged.segments]
    assert texts == ["hello", "there", "world"], texts


def test_merge_results_trims_partial_boundary_overlap():
    """A later-chunk segment that only partially overlaps the previous
    segment is trimmed (no speech lost, no duplication)."""
    chunk0 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 10.5, "first chunk")],
    )
    chunk1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 8.0, "next chunk")],
    )
    merged = t._merge_results([(0.0, chunk0), (10.0, chunk1)], 20.0)
    assert len(merged.segments) == 2
    assert merged.segments[1].start == 10.5  # trimmed to previous end
    assert merged.segments[1].end == 18.0


def test_merge_results_carries_words_through():
    word = t.TranscriptWord(start=0.0, end=1.0, text="hi", probability=0.9)
    chunk0 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[
            t.TranscriptSegmentResult(0.0, 5.0, "hi", 0.9, words=[word])
        ],
    )
    merged = t._merge_results([(0.0, chunk0)], 10.0)
    assert merged.segments[0].words == [word]


def test_merge_results_drops_prefix_duplicate_boundary_segment():
    """A contained boundary segment that is a PREFIX of the previous one
    (the overlap tail cut mid-sentence) is the same utterance — dropped."""
    chunk0 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 10.5, "hello there")],
    )
    chunk1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 0.4, "hello"), _seg(0.4, 5.0, "world")],
    )
    merged = t._merge_results([(0.0, chunk0), (10.0, chunk1)], 20.0)
    texts = [s.text for s in merged.segments]
    # "hello" (10.0-10.4) is a prefix of "hello there" → duplicate.
    assert texts == ["hello there", "world"], texts


def test_merge_results_keeps_contained_different_utterance():
    """A contained boundary segment that is NOT a prefix/duplicate of the
    previous segment is real speech the two chunks heard differently and
    must NOT be dropped (content must not be lost)."""
    chunk0 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 10.5, "okay thanks")],
    )
    chunk1 = t.TranscriptionResult(
        language="en", duration=10.0,
        segments=[_seg(0.0, 0.4, "okay bye"), _seg(0.4, 5.0, "next")],
    )
    merged = t._merge_results([(0.0, chunk0), (10.0, chunk1)], 20.0)
    texts = [s.text for s in merged.segments]
    # "okay bye" ≠ "okay thanks" and is no prefix → kept, not dropped.
    assert texts == ["okay thanks", "okay bye", "next"], texts


# ---------------------------------------------------------------------------
# _transcribe_kwargs (quality-focused decode settings)
# ---------------------------------------------------------------------------


def test_transcribe_kwargs_defaults_are_quality_focused(monkeypatch):
    """The default decode settings must keep quiet speech: beam 5,
    gentle VAD threshold, relaxed no-speech skip, previous-text
    conditioning with an n-gram guard, and word timestamps ON."""
    _with_env(
        monkeypatch,
        WHISPER_BEAM_SIZE=5,
        WHISPER_VAD_THRESHOLD=0.35,
        WHISPER_NO_SPEECH_THRESHOLD=0.9,
        WHISPER_LOG_PROB_THRESHOLD=-2.0,
        WHISPER_WORD_TIMESTAMPS=True,
    )
    kwargs = t._transcribe_kwargs(get_settings())
    assert kwargs["beam_size"] == 5
    assert kwargs["vad_filter"] is True
    assert kwargs["vad_parameters"] == {"threshold": 0.35}
    assert kwargs["no_speech_threshold"] == 0.9
    assert kwargs["log_prob_threshold"] == -2.0
    assert kwargs["condition_on_previous_text"] is True
    assert kwargs["no_repeat_ngram_size"] == 3
    assert kwargs["word_timestamps"] is True
    # Temperature fallback list re-decodes low-confidence segments.
    assert kwargs["temperature"] == [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
    # Language is pinned to English by default (prevents script
    # hallucination on noisy audio from auto-detection misfires).
    assert kwargs["language"] == "en"


def test_transcribe_kwargs_language_pinned_by_default(monkeypatch):
    """WHISPER_LANGUAGE defaults to 'en' and reaches transcribe kwargs;
    an empty value re-enables auto-detection (no language key)."""
    _with_env(monkeypatch, WHISPER_LANGUAGE="en")
    assert t._transcribe_kwargs(get_settings())["language"] == "en"
    _with_env(monkeypatch, WHISPER_LANGUAGE="")
    assert "language" not in t._transcribe_kwargs(get_settings())
