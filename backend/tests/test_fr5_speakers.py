"""Regression test for the synthetic speaker fallback (FR-5).

The synthetic fallback is used ONLY when real pyannote diarization is
unavailable (dev/testing). It must surface more than the 2-3 speakers the
old 0<->1 toggle logic collapsed to: a meeting with 5 distinct turns should
rotate through SPEAKER_00..SPEAKER_04.

The production path (real pyannote diarization) is covered separately; this
file pins the synthetic heuristic so it does not regress.
"""

import pytest

from app.pipeline import _synthetic_speakers


class _Seg:
    """Minimal stand-in for a transcript segment (start/end only)."""

    def __init__(self, start: float, end: float) -> None:
        self.start = start
        self.end = end


def test_synthetic_speakers_5_person_rotation() -> None:
    """5 turns separated by gaps > 1.5s rotate through 5 distinct labels.

    Reproduces the bug where the old toggle logic (``current = 1 - current``)
    collapsed 5 speakers to SPEAKER_00/01, while the rotation logic
    (``current = (current + 1) % pool``) preserves all 5 distinct labels.
    """
    segments = [
        _Seg(0.0, 1.0),    # SPEAKER_00
        _Seg(2.6, 3.6),    # SPEAKER_01 (gap 1.6s > 1.5s)
        _Seg(5.3, 6.3),    # SPEAKER_02 (gap 1.7s > 1.5s)
        _Seg(8.1, 9.1),    # SPEAKER_03 (gap 1.8s > 1.5s)
        _Seg(10.9, 11.9),  # SPEAKER_04 (gap 1.8s > 1.5s)
    ]

    labels = _synthetic_speakers(segments, max_speakers=8)

    # The 5 turns must yield 5 distinct speakers, not collapse to fewer.
    assert labels == [
        "SPEAKER_00",
        "SPEAKER_01",
        "SPEAKER_02",
        "SPEAKER_03",
        "SPEAKER_04",
    ]
    assert len(set(labels)) == 5


def test_synthetic_speakers_respects_pool_bound() -> None:
    """The rotation never exceeds the configured pool (no SPEAKER_-1/overflow)."""
    segments = [_Seg(0.0 + i * 3.0, 0.5 + i * 3.0) for i in range(10)]
    labels = _synthetic_speakers(segments, max_speakers=3)

    assert len(set(labels)) == 3
    for label in labels:
        assert label in {"SPEAKER_00", "SPEAKER_01", "SPEAKER_02"}
