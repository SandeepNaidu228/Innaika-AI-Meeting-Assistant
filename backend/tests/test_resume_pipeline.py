"""Auto-resume of meetings interrupted by a server restart.

The pipeline runs as an in-process asyncio task, so a server restart
(crash / reload / deploy) kills any in-flight transcription or
diarization. On startup ``_recover_orphaned_meetings`` marks those
meetings FAILED; when ``AUTO_RESUME_INTERRUPTED_MEETINGS`` is enabled
it also re-kicks the pipeline via ``resume_pipeline``, which:

- Restarts from scratch (``run_pipeline``) when no transcript segments
  exist (the expensive audio stages never completed).
- Skips transcription + diarization when segments already exist,
  jumping straight to the post-READY hooks, skipping the summary when a
  ``Summary`` row exists and the action-item extraction when a previous
  ``EXTRACT_ACTIONS`` run SUCCEEDED (no duplicate rows / emails).

Coverage
--------
- ``resume_pipeline`` delegates to ``run_pipeline`` when no segments.
- ``resume_pipeline`` skips the audio stages when segments exist.
- Existing ``Summary`` / successful ``EXTRACT_ACTIONS`` are not re-run.
- ``_recover_orphaned_meetings`` kicks ``start_pipeline_background(…,
  resume=True)`` when enabled, and does not when disabled.
"""

import io
import uuid
from datetime import datetime

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.main import _recover_orphaned_meetings
from app.models import (
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.pipeline import resume_pipeline


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting(client, title: str = "Resume test") -> str:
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
    assert response.status_code == 201
    return response.json()["id"]


async def _set_status(meeting_id: str, status: MeetingStatus) -> None:
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = status
        await session.commit()


async def _add_segment(meeting_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                speaker_name=None,
                start_time=0.0,
                end_time=5.0,
                text="We discussed the Q3 roadmap.",
                confidence=0.9,
            )
        )
        await session.commit()


async def _add_summary(meeting_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Summary(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                executive_summary="Existing summary.",
                key_points="[]",
                decisions="[]",
                risks="[]",
                next_steps="[]",
                model="test",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        await session.commit()


async def _add_success_extract_job(meeting_id: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            JobRun(
                meeting_id=meeting_id,
                job_type=JobType.EXTRACT_ACTIONS,
                status=JobStatus.SUCCESS,
                started_at=datetime.utcnow(),
                finished_at=datetime.utcnow(),
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# resume_pipeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_delegates_to_full_pipeline_when_no_segments(
    client, monkeypatch
):
    """No transcript segments → the audio stages never finished, so
    ``resume_pipeline`` must delegate to the full ``run_pipeline``."""
    meeting_id = await _create_meeting(client, title="Resume no segments")
    # Mark it as the startup recovery would have done.
    await _set_status(meeting_id, MeetingStatus.FAILED)

    calls: list[str] = []
    original_run = None

    import app.pipeline as pipeline_module

    async def _recording_run(mid: str) -> None:
        calls.append(mid)
        # Let the real pipeline run so the meeting transitions out of
        # PROCESSING (whisper is mocked missing below for determinism).
        assert original_run is not None
        await original_run(mid)

    original_run = pipeline_module.run_pipeline
    monkeypatch.setattr(pipeline_module, "run_pipeline", _recording_run)
    # Force the missing-whisper path so the full pipeline ends FAILED
    # deterministically (it never touches the network).
    monkeypatch.setattr(
        "app.pipeline.whisper_is_available", lambda: False
    )

    await resume_pipeline(meeting_id)

    assert calls == [meeting_id]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        # The full pipeline ran and (with whisper missing) marked FAILED.
        assert meeting.status == MeetingStatus.FAILED


@pytest.mark.asyncio
async def test_resume_skips_audio_stages_when_segments_exist(
    client, monkeypatch
):
    """Segments already stored → transcription + diarization are done.
    The audio stages must NOT be re-run; the meeting jumps straight to
    READY and the post-READY hooks."""
    meeting_id = await _create_meeting(client, title="Resume with segments")
    await _add_segment(meeting_id)
    await _set_status(meeting_id, MeetingStatus.FAILED)

    import app.pipeline as pipeline_module

    # Any call to the audio stages means we failed to skip them.
    def _boom(*args, **kwargs):
        raise AssertionError("audio stages must be skipped on resume")

    monkeypatch.setattr(pipeline_module, "transcribe_file", _boom)
    monkeypatch.setattr(pipeline_module, "diarize_file", _boom)
    monkeypatch.setattr(pipeline_module, "_ffmpeg_to_wav", _boom)
    # Record whether the post-READY hooks ran.
    summary_calls: list[str] = []
    actions_calls: list[str] = []

    async def _rec_summary(mid: str) -> None:
        summary_calls.append(mid)

    async def _rec_actions(mid: str) -> None:
        actions_calls.append(mid)

    monkeypatch.setattr(pipeline_module, "_run_summary_after_ready", _rec_summary)
    monkeypatch.setattr(
        pipeline_module, "_run_action_items_after_summary", _rec_actions
    )
    # Silence the downstream hooks we don't care about.
    monkeypatch.setattr(pipeline_module, "_run_jira_push_after_action_items", _noop)
    monkeypatch.setattr(pipeline_module, "_run_embeddings_after_summary", _noop)
    monkeypatch.setattr(
        "app.services.meeting_email.send_meeting_summary_email", _noop
    )

    await resume_pipeline(meeting_id)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.READY
    # The hooks ran exactly once, on the resume path.
    assert summary_calls == [meeting_id]
    assert actions_calls == [meeting_id]


@pytest.mark.asyncio
async def test_resume_skips_existing_summary_and_actions(client, monkeypatch):
    """When the ``Summary`` row exists AND a previous ``EXTRACT_ACTIONS``
    run SUCCEEDED, the resume must not re-run those hooks (no duplicate
    rows / re-sent per-assignee emails)."""
    meeting_id = await _create_meeting(client, title="Resume already done")
    await _add_segment(meeting_id)
    await _add_summary(meeting_id)
    await _add_success_extract_job(meeting_id)
    await _set_status(meeting_id, MeetingStatus.FAILED)

    import app.pipeline as pipeline_module

    def _boom(*args, **kwargs):
        raise AssertionError("audio stages must be skipped on resume")

    monkeypatch.setattr(pipeline_module, "transcribe_file", _boom)
    monkeypatch.setattr(pipeline_module, "diarize_file", _boom)
    monkeypatch.setattr(pipeline_module, "_ffmpeg_to_wav", _boom)

    summary_calls: list[str] = []
    actions_calls: list[str] = []

    async def _rec_summary(mid: str) -> None:
        summary_calls.append(mid)

    async def _rec_actions(mid: str) -> None:
        actions_calls.append(mid)

    monkeypatch.setattr(pipeline_module, "_run_summary_after_ready", _rec_summary)
    monkeypatch.setattr(
        pipeline_module, "_run_action_items_after_summary", _rec_actions
    )
    monkeypatch.setattr(pipeline_module, "_run_jira_push_after_action_items", _noop)
    monkeypatch.setattr(pipeline_module, "_run_embeddings_after_summary", _noop)
    monkeypatch.setattr(
        "app.services.meeting_email.send_meeting_summary_email", _noop
    )

    await resume_pipeline(meeting_id)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.READY
    assert summary_calls == []
    assert actions_calls == []


@pytest.mark.asyncio
async def test_resume_still_runs_downstream_hooks_when_summary_actions_exist(
    client, monkeypatch,
):
    """A meeting interrupted AFTER summary + action extraction but BEFORE
    the Jira push / embedding steps must still get those downstream hooks
    on resume (they are idempotent). The skip flags only suppress the
    summary + extraction themselves."""
    meeting_id = await _create_meeting(client, title="Resume downstream")
    await _add_segment(meeting_id)
    await _add_summary(meeting_id)
    await _add_success_extract_job(meeting_id)
    await _set_status(meeting_id, MeetingStatus.FAILED)

    import app.pipeline as pipeline_module

    def _boom(*args, **kwargs):
        raise AssertionError("audio stages must be skipped on resume")

    monkeypatch.setattr(pipeline_module, "transcribe_file", _boom)
    monkeypatch.setattr(pipeline_module, "diarize_file", _boom)
    monkeypatch.setattr(pipeline_module, "_ffmpeg_to_wav", _boom)
    monkeypatch.setattr(pipeline_module, "_run_summary_after_ready", _noop)
    monkeypatch.setattr(
        pipeline_module, "_run_action_items_after_summary", _noop
    )

    jira_calls: list[str] = []
    embed_calls: list[str] = []
    email_calls: list[str] = []

    async def _rec_jira(mid: str) -> None:
        jira_calls.append(mid)

    async def _rec_embed(mid: str) -> None:
        embed_calls.append(mid)

    async def _rec_email(mid: str) -> None:
        email_calls.append(mid)

    monkeypatch.setattr(
        pipeline_module, "_run_jira_push_after_action_items", _rec_jira
    )
    monkeypatch.setattr(
        pipeline_module, "_run_embeddings_after_summary", _rec_embed
    )
    monkeypatch.setattr(
        "app.services.meeting_email.send_meeting_summary_email", _rec_email
    )
    # Jira auto-push and the auto-email are off by default in the test
    # env; force them on so the resume path must actually invoke the
    # downstream hooks.
    monkeypatch.setattr(
        "app.pipeline.get_settings",
        lambda: _settings_with(jira_auto_push=True, email_auto_send=True),
    )

    await resume_pipeline(meeting_id)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.READY
    # Downstream hooks must still run even though summary/actions were
    # skipped (they are idempotent and may never have completed).
    assert jira_calls == [meeting_id]
    assert embed_calls == [meeting_id]
    assert email_calls == [meeting_id]


def _settings_with(**overrides):
    """Return a Settings instance with the given fields overridden."""
    settings = get_settings()
    return settings.model_copy(update=overrides)


# ---------------------------------------------------------------------------
# Startup recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recovery_kicks_resume_when_enabled(client, monkeypatch):
    """With auto-resume enabled (and the auto-pipeline not disabled), the
    startup recovery must re-kick each interrupted meeting with
    ``resume=True`` after marking it FAILED."""
    meeting_id = await _create_meeting(client, title="Recovery resume")
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.PROCESSING
        await session.commit()

    kicked: list[tuple[str, bool]] = []

    def _recording_start(mid: str, *, resume: bool = False):
        kicked.append((mid, resume))

    import app.main as main_module

    monkeypatch.setattr(main_module, "start_pipeline_background", _recording_start)
    monkeypatch.setenv("AUTO_RESUME_INTERRUPTED_MEETINGS", "true")
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "false")
    get_settings.cache_clear()

    await _recover_orphaned_meetings()

    assert (meeting_id, True) in kicked
    # The meeting was first flipped to FAILED so the dashboard shows the
    # truth while the resume task runs.
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.FAILED
        assert "interrupted by server restart" in (meeting.error_message or "").lower()


@pytest.mark.asyncio
async def test_recovery_does_not_resume_when_disabled(client, monkeypatch):
    """With ``AUTO_RESUME_INTERRUPTED_MEETINGS=false`` the recovery only
    marks the meeting FAILED — it must NOT kick a resume task."""
    meeting_id = await _create_meeting(client, title="Recovery no resume")
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.PROCESSING
        await session.commit()

    kicked: list[tuple[str, bool]] = []

    def _recording_start(mid: str, *, resume: bool = False):
        kicked.append((mid, resume))

    import app.main as main_module

    monkeypatch.setattr(main_module, "start_pipeline_background", _recording_start)
    monkeypatch.setenv("AUTO_RESUME_INTERRUPTED_MEETINGS", "false")
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "false")
    get_settings.cache_clear()

    await _recover_orphaned_meetings()

    assert kicked == []
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.FAILED


async def _noop(*args, **kwargs):
    return None


# ---------------------------------------------------------------------------
# Reprocess endpoint: resume-aware
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reprocess_resumes_when_segments_exist(client, monkeypatch):
    """``POST /reprocess`` on a meeting that already has transcript
    segments must kick the pipeline with ``resume=True`` (skip the
    expensive audio stages) instead of a full re-transcription."""
    meeting_id = await _create_meeting(client, title="Reprocess with segments")
    await _add_segment(meeting_id)

    kicked: list[tuple[str, bool]] = []

    def _recording_start(mid: str, *, resume: bool = False):
        kicked.append((mid, resume))

    import app.api.routes.meetings as meetings_module

    monkeypatch.setattr(
        meetings_module, "start_pipeline_background", _recording_start
    )

    response = await client.post(f"/api/meetings/{meeting_id}/reprocess")
    assert response.status_code == 202
    assert kicked == [(meeting_id, True)]


@pytest.mark.asyncio
async def test_reprocess_full_restart_when_no_segments(client, monkeypatch):
    """No transcript segments → reprocess must stay a full restart
    (``resume=False``) because there is nothing to resume from."""
    meeting_id = await _create_meeting(client, title="Reprocess no segments")

    kicked: list[tuple[str, bool]] = []

    def _recording_start(mid: str, *, resume: bool = False):
        kicked.append((mid, resume))

    import app.api.routes.meetings as meetings_module

    monkeypatch.setattr(
        meetings_module, "start_pipeline_background", _recording_start
    )

    response = await client.post(f"/api/meetings/{meeting_id}/reprocess")
    assert response.status_code == 202
    assert kicked == [(meeting_id, False)]
