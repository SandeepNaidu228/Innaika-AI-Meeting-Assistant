"""Tests for the live processing-stage field and the synthetic
speaker fallback used when diarization is unavailable.

- ``GET /api/meetings/{id}`` exposes ``processing_stage`` so the
  frontend can render a live status (Transcribing / Diarizing /
  Generating summary / ...).
- :func:`app.pipeline._synthetic_speakers` produces varied speaker
  labels even for continuous audio with no pauses (the old code
  assigned every segment to ``SPEAKER_00``).
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import Meeting
from app.pipeline import _diarization_budget, _synthetic_speakers


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting(client) -> str:
    files = {"file": ("sample.wav", io.BytesIO(_wav_bytes()), "audio/wav")}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Stage test"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_meeting_read_exposes_processing_stage(client):
    """``processing_stage`` is serialized on the meeting read model."""
    meeting_id = await _create_meeting(client)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.processing_stage = "TRANSCRIBING"
        await session.commit()

    response = await client.get(f"/api/meetings/{meeting_id}")
    assert response.status_code == 200
    assert response.json()["processing_stage"] == "TRANSCRIBING"


@pytest.mark.asyncio
async def test_meeting_list_exposes_processing_stage(client):
    """``processing_stage`` is serialized on the meetings list too."""
    meeting_id = await _create_meeting(client)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.processing_stage = "DIARIZING"
        await session.commit()

    response = await client.get("/api/meetings")
    assert response.status_code == 200
    row = next(m for m in response.json()["items"] if m["id"] == meeting_id)
    assert row["processing_stage"] == "DIARIZING"


def _segment(start: float, end: float) -> SimpleNamespace:
    return SimpleNamespace(start=start, end=end)


def test_synthetic_speakers_vary_on_pauses():
    """A pause > 1.5s flips the speaker label."""
    segments = [
        _segment(0.0, 3.0),
        _segment(3.2, 6.0),  # gap 0.2s → same speaker
        _segment(8.0, 11.0),  # gap 2.0s → speaker flips
        _segment(11.5, 14.0),
    ]
    labels = _synthetic_speakers(segments)
    assert labels[0] == labels[1]
    assert labels[1] != labels[2], "pause should flip the speaker"


def test_synthetic_speakers_vary_on_continuous_speech():
    """Continuous audio with no pauses still gets varied labels (the
    45s block fallback), instead of every segment being SPEAKER_00."""
    # 12 segments of 5s each, back-to-back → 60s of continuous speech.
    segments = [_segment(i * 5.0, (i + 1) * 5.0) for i in range(12)]
    labels = _synthetic_speakers(segments)
    assert len(set(labels)) > 1, (
        f"continuous audio produced a single label: {set(labels)}"
    )


def test_synthetic_speakers_never_produce_negative_label():
    """Regression: the pause toggle used ``1 - current`` which wrapped
    ``SPEAKER_02`` to ``SPEAKER_-1`` after the 45s rotation moved the
    label past 1 (visible on long meetings, where synthetic labels are
    now the common path). A pause after a rotated label must reset to a
    valid non-negative label, never go negative."""
    # 18 segments of 40s starting 40.5s apart (0.5s gaps): the 45s
    # rotation cycles through the configured pool.
    segments = [_segment(i * 40.5, i * 40.5 + 40.0) for i in range(18)]
    # A long pause (>1.5s) now triggers the toggle.
    segments.append(_segment(780.0, 790.0))
    labels = _synthetic_speakers(segments)
    assert all(label.startswith("SPEAKER_") for label in labels)
    assert not any("-" in label for label in labels)
    assert not any(label.endswith("_") for label in labels)


def test_synthetic_speakers_support_more_than_three():
    """No hard-coded 3-speaker cap: a meeting with many distinct long
    turn-blocks produces SPEAKER_03, SPEAKER_04, ... (configurable pool)."""
    # 10 contiguous 50s segments (no pauses): each 50s block exceeds the
    # 45s rotation threshold and rotates to the next label.
    segments = [_segment(i * 50.0, (i + 1) * 50.0) for i in range(10)]
    labels = _synthetic_speakers(segments)
    uniq = set(labels)
    assert len(uniq) > 3, f"only {len(uniq)} distinct synthetic speakers"
    assert "SPEAKER_03" in uniq, uniq


# ---------------------------------------------------------------------------
# _diarization_budget (fast-mode adaptive time-box)
# ---------------------------------------------------------------------------


def test_diarization_budget_capped_by_max_wait(monkeypatch):
    """Fast mode caps the wait at DIARIZATION_MAX_WAIT even for long audio."""
    monkeypatch.setenv("DIARIZATION_MAX_WAIT", "240")
    monkeypatch.setenv("DIARIZATION_TIMEOUT", "1800")
    get_settings.cache_clear()
    with patch("app.pipeline.audio_duration", return_value=2560.0):
        budget = _diarization_budget(get_settings(), Path("/x.wav"))
    assert budget == 240.0


def test_diarization_budget_adaptive_tightens_for_long_audio(monkeypatch):
    """The pyannote-CPU-time estimate (~3.5x realtime + margin) grows past
    DIARIZATION_MAX_WAIT for long audio, so the cap wins and the
    pipeline does not wait for pyannote output that cannot arrive."""
    monkeypatch.setenv("DIARIZATION_MAX_WAIT", "900")
    monkeypatch.setenv("DIARIZATION_TIMEOUT", "1800")
    get_settings.cache_clear()
    with patch("app.pipeline.audio_duration", return_value=7200.0):
        budget = _diarization_budget(get_settings(), Path("/x.wav"))
    # 7200 * 3.5 + 30 = 25230 > max_wait 900 → capped at 900.
    assert budget == 900.0


def test_diarization_budget_gives_short_audio_real_diarization_time(monkeypatch):
    """Short clips get enough budget for pyannote to actually finish on
    CPU (~5x realtime + margin) — the old transcription-time formula
    starved a 20s clip to 60s, so real speaker labels never appeared."""
    monkeypatch.setenv("DIARIZATION_MAX_WAIT", "600")
    monkeypatch.setenv("DIARIZATION_TIMEOUT", "900")
    get_settings.cache_clear()
    with patch("app.pipeline.audio_duration", return_value=20.0):
        budget = _diarization_budget(get_settings(), Path("/x.wav"))
    # 20 * 5 + 60 = 160s — comfortably above the ~70s pyannote needs.
    assert budget == pytest.approx(160.0)


def test_diarization_budget_zero_max_wait_restores_legacy_timeout(monkeypatch):
    """DIARIZATION_MAX_WAIT=0 keeps the legacy contract: the wait is
    bounded only by DIARIZATION_TIMEOUT (no adaptive tightening)."""
    monkeypatch.setenv("DIARIZATION_MAX_WAIT", "0")
    monkeypatch.setenv("DIARIZATION_TIMEOUT", "1800")
    get_settings.cache_clear()
    with patch("app.pipeline.audio_duration", return_value=2560.0):
        budget = _diarization_budget(get_settings(), Path("/x.wav"))
    assert budget == 1800.0


def test_diarization_budget_missing_duration_uses_max_wait(monkeypatch):
    """When the audio duration cannot be probed, the budget falls back
    to DIARIZATION_MAX_WAIT (no adaptive tightening)."""
    monkeypatch.setenv("DIARIZATION_MAX_WAIT", "240")
    monkeypatch.setenv("DIARIZATION_TIMEOUT", "1800")
    get_settings.cache_clear()
    with patch("app.pipeline.audio_duration", return_value=None):
        budget = _diarization_budget(get_settings(), Path("/x.wav"))
    assert budget == 240.0
