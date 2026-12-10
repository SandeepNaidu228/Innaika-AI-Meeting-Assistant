"""Tests for the automatic finalize retry job (``app.scheduler.run_auto_finalize``).

The pipeline attempts the LLM summary + action-item hooks once when a
meeting reaches ``READY``. When Ollama is temporarily unavailable (or too
slow), the meeting stays ``READY`` but has no summary / action items.
This module pins the scheduler job that periodically re-attempts those
meetings so the outputs appear automatically once Ollama is back.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting(client, *, title: str = "auto-finalize") -> str:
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
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        meeting.duration_seconds = 60.0
        meeting.language = "en"
        await session.flush()
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=5.0,
                text="Alice will draft the spec.",
                confidence=0.9,
            )
        )
        await session.commit()
    return meeting_id


async def _add_job_run(
    meeting_id: str,
    job_type: JobType,
    status: JobStatus,
    *,
    minutes_ago: float | None = None,
    error: str | None = None,
) -> None:
    now = datetime.utcnow()
    finished = now - timedelta(minutes=minutes_ago) if minutes_ago is not None else now
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            JobRun(
                meeting_id=meeting_id,
                job_type=job_type,
                status=status,
                started_at=finished,
                finished_at=finished,
                error_message=error,
            )
        )
        await session.commit()


async def _add_summary(meeting_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Summary(
                id=f"sum-{meeting_id[:8]}",
                meeting_id=meeting_id,
                executive_summary="Already generated.",
                key_points=json.dumps(["k"]),
                decisions=json.dumps([]),
                risks=json.dumps([]),
                next_steps=json.dumps([]),
                model="llama3:8b",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# Behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_finalize_disabled_returns_empty(client, monkeypatch):
    """``ENABLE_AUTO_FINALIZE=false`` → the job is a no-op even when a
    READY meeting is missing its summary."""
    settings = get_settings()
    original = settings.enable_auto_finalize
    settings.enable_auto_finalize = False
    try:
        meeting_id = await _create_meeting(client)
        await _add_job_run(
            meeting_id, JobType.SUMMARIZE, JobStatus.FAILED,
            minutes_ago=60, error="Ollama unreachable: old failure",
        )

        from app.scheduler import run_auto_finalize

        assert await run_auto_finalize() == []
    finally:
        settings.enable_auto_finalize = original


@pytest.mark.asyncio
async def test_auto_finalize_retries_meeting_missing_summary(client, monkeypatch):
    """A READY meeting with no Summary and a stale FAILED SUMMARIZE run
    is re-processed automatically (summary + action-items hooks fire)."""
    meeting_id = await _create_meeting(client)
    # The pipeline tried once a while ago and Ollama was down.
    await _add_job_run(
        meeting_id, JobType.SUMMARIZE, JobStatus.FAILED,
        minutes_ago=60, error="Ollama unreachable: ReadTimeout",
    )

    calls: list[str] = []

    async def _spy_summary(mid: str) -> None:
        calls.append(f"summary:{mid}")

    async def _spy_actions(mid: str) -> None:
        calls.append(f"actions:{mid}")

    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _spy_summary
    )
    monkeypatch.setattr(
        "app.pipeline._run_action_items_after_summary", _spy_actions
    )

    from app.scheduler import run_auto_finalize

    processed = await run_auto_finalize()

    assert processed == [meeting_id]
    # Order: summary first, then action items.
    assert calls == [f"summary:{meeting_id}", f"actions:{meeting_id}"]


@pytest.mark.asyncio
async def test_auto_finalize_skips_fully_processed_meeting(client, monkeypatch):
    """A READY meeting that already has a Summary row AND a successful
    ``EXTRACT_ACTIONS`` run needs nothing more — the job must not
    touch it at all."""
    meeting_id = await _create_meeting(client)
    await _add_summary(meeting_id)
    await _add_job_run(
        meeting_id, JobType.EXTRACT_ACTIONS, JobStatus.SUCCESS, minutes_ago=30
    )

    calls: list[str] = []

    async def _spy_summary(mid: str) -> None:
        calls.append(f"summary:{mid}")

    async def _spy_actions(mid: str) -> None:
        calls.append(f"actions:{mid}")

    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _spy_summary
    )
    monkeypatch.setattr(
        "app.pipeline._run_action_items_after_summary", _spy_actions
    )

    from app.scheduler import run_auto_finalize

    processed = await run_auto_finalize()

    assert meeting_id not in processed
    assert calls == []


@pytest.mark.asyncio
async def test_auto_finalize_respects_cooldown(client, monkeypatch):
    """A meeting whose last LLM attempt finished inside the cooldown
    window (``AUTO_FINALIZE_RETRY_MIN``) is skipped on this tick."""
    meeting_id = await _create_meeting(client)
    # Attempted very recently (1 min ago) → still inside the 5 min cooldown.
    await _add_job_run(
        meeting_id, JobType.SUMMARIZE, JobStatus.FAILED,
        minutes_ago=1, error="Ollama unreachable: ReadTimeout",
    )

    calls: list[str] = []

    async def _spy_summary(mid: str) -> None:
        calls.append(mid)

    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _spy_summary
    )

    from app.scheduler import run_auto_finalize

    processed = await run_auto_finalize()

    assert meeting_id not in processed
    assert calls == []


@pytest.mark.asyncio
async def test_auto_finalize_skips_actions_when_extractor_succeeded(
    client, monkeypatch
):
    """Action items are only re-extracted when no previous
    ``EXTRACT_ACTIONS`` run ever SUCCEEDED — re-running would create
    duplicate rows and re-send the per-assignee emails."""
    meeting_id = await _create_meeting(client)
    # Summary is missing (so the summary side runs) but the extractor
    # already succeeded in the past.
    await _add_job_run(
        meeting_id, JobType.EXTRACT_ACTIONS, JobStatus.SUCCESS, minutes_ago=30
    )

    calls: list[str] = []

    async def _spy_summary(mid: str) -> None:
        calls.append(f"summary:{mid}")

    async def _spy_actions(mid: str) -> None:
        calls.append(f"actions:{mid}")

    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _spy_summary
    )
    monkeypatch.setattr(
        "app.pipeline._run_action_items_after_summary", _spy_actions
    )

    from app.scheduler import run_auto_finalize

    processed = await run_auto_finalize()

    assert processed == [meeting_id]
    assert calls == [f"summary:{meeting_id}"], (
        "action-items hook must not re-run when the extractor succeeded"
    )


@pytest.mark.asyncio
async def test_auto_finalize_does_not_run_on_failed_meeting(client, monkeypatch):
    """Only READY meetings are considered — a FAILED meeting is never
    touched by the retry job."""
    factory = get_session_factory()
    meeting_id = await _create_meeting(client)
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.FAILED
        meeting.error_message = "transcription failed"
        await session.commit()

    calls: list[str] = []

    async def _spy_summary(mid: str) -> None:
        calls.append(mid)

    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _spy_summary
    )

    from app.scheduler import run_auto_finalize

    processed = await run_auto_finalize()

    assert meeting_id not in processed
    assert calls == []


# ---------------------------------------------------------------------------
# Bounded hooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_hook_bounded_caps_hung_llm_call():
    """A hook that hangs past its budget is aborted instead of wedging
    the retry job forever."""
    import asyncio

    from app.scheduler import _run_hook_bounded

    async def _hung_hook(meeting_id):  # noqa: ARG001
        await asyncio.sleep(30)

    start = asyncio.get_running_loop().time()
    with pytest.raises(asyncio.TimeoutError):
        await _run_hook_bounded(_hung_hook, "m1", budget=0.1)
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed < 5, f"hung hook was not bounded (took {elapsed:.1f}s)"


@pytest.mark.asyncio
async def test_run_hook_bounded_passes_fast_hook():
    """A hook that completes quickly is not disturbed by the budget."""
    from app.scheduler import _run_hook_bounded

    calls: list[str] = []

    async def _fast_hook(meeting_id: str) -> None:
        calls.append(meeting_id)

    await _run_hook_bounded(_fast_hook, "m2", budget=10.0)
    assert calls == ["m2"]


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_finalize_job_is_registered(monkeypatch):
    """The scheduler registers the ``auto_finalize_meetings`` job."""
    from app import scheduler as scheduler_module

    monkeypatch.setenv("DISABLE_SCHEDULER", "false")
    scheduler_module.set_disabled(False)
    scheduler_module.stop_scheduler()
    try:
        scheduler = scheduler_module.start_scheduler()
        assert scheduler is not None
        job_ids = {j.id for j in scheduler.get_jobs()}
        assert "auto_finalize_meetings" in job_ids
    finally:
        scheduler_module.stop_scheduler()
