import asyncio
import logging
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    JiraLink,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.services.diarize import (
    assign_speaker,
    diarization_is_available,
    diarize_file,
    memory_diagnostics,
    split_segments_by_speaker,
)
from app.services.storage import get_storage
from app.services.transcribe import (
    audio_duration,
    release_whisper_model,
    transcribe_file,
    whisper_is_available,
)

logger = logging.getLogger("ama.pipeline")


async def _get_meeting(session: AsyncSession, meeting_id: str) -> Meeting | None:
    return (
        await session.execute(select(Meeting).where(Meeting.id == meeting_id))
    ).scalar_one_or_none()


async def _create_job(
    session: AsyncSession, meeting_id: str, job_type: JobType
) -> str:
    job = JobRun(
        meeting_id=meeting_id,
        job_type=job_type,
        status=JobStatus.RUNNING,
        started_at=datetime.utcnow(),
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job.id


async def _finish_job(
    session: AsyncSession, job_id: str, success: bool, error: str | None = None
) -> None:
    job = (
        await session.execute(select(JobRun).where(JobRun.id == job_id))
    ).scalar_one_or_none()
    if job is None:
        return
    job.status = JobStatus.SUCCESS if success else JobStatus.FAILED
    job.finished_at = datetime.utcnow()
    if error:
        job.error_message = error
    await session.commit()


async def _set_meeting_failed(meeting_id: str, error: str) -> None:
    """Conditionally mark a meeting as FAILED. Only applies the update if the
    meeting is currently PROCESSING. This prevents the pipeline from
    overwriting a meeting that was set to READY or FAILED externally (e.g.,
    by a test fixture or by the cancel endpoint).

    The current ``processing_stage`` is deliberately KEPT so the UI can
    show exactly which pipeline step the meeting failed at.
    """
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .where(Meeting.status == MeetingStatus.PROCESSING)
            .values(status=MeetingStatus.FAILED, error_message=error)
        )
        await session.commit()
        return result.rowcount > 0


async def _set_meeting_processing(meeting_id: str) -> bool:
    """Conditionally mark a meeting as PROCESSING. Only applies the update if
    the meeting is currently UPLOADED or FAILED.

    Clears the previous ``processing_stage`` (e.g. a stale failure point
    from a reprocessed FAILED meeting) so a fresh pipeline run starts
    clean.
    """
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .where(Meeting.status.in_({MeetingStatus.UPLOADED, MeetingStatus.FAILED}))
            .values(
                status=MeetingStatus.PROCESSING,
                error_message=None,
                processing_stage=None,
            )
        )
        await session.commit()
        return result.rowcount > 0


async def _set_meeting_ready(meeting_id: str) -> bool:
    """Conditionally mark a meeting as READY. Only applies the update if the
    meeting is currently PROCESSING (i.e., the pipeline is the one finishing it).
    """
    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .where(Meeting.status == MeetingStatus.PROCESSING)
            .values(status=MeetingStatus.READY, processing_stage=None)
        )
        await session.commit()
        return result.rowcount > 0


async def _set_processing_stage(meeting_id: str, stage: str | None) -> None:
    """Update the meeting's human-readable pipeline stage (best-effort).

    The stage is applied while the meeting is PROCESSING (audio stages)
    or READY (post-READY hooks like summary / action items / Jira /
    indexing / email run with the meeting already READY). It is never
    applied once the meeting is FAILED, so the stage left behind by
    :func:`_set_meeting_failed` stays as the visible failure point.
    ``None`` clears the stage.
    """
    factory = get_session_factory()
    async with factory() as session:
        await session.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .where(Meeting.status.in_({MeetingStatus.PROCESSING, MeetingStatus.READY}))
            .values(processing_stage=stage)
        )
        await session.commit()


def _ffmpeg_to_wav(src: Path, dst: Path) -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(src),
                "-ac",
                "1",
                "-ar",
                "16000",
                str(dst),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=600,
        )
        return True
    except Exception as exc:
        logger.warning("ffmpeg.failed", extra={"error": str(exc)})
        return False


def _fallback_processed(src: Path, dst: Path) -> Path:
    from app.services.audio_decode import write_pcm_wav

    try:
        write_pcm_wav(src, dst)
    except Exception:
        # Preserve the original for transcription engines with their own decoder.
        logger.warning("pipeline.pyav_conversion_failed", exc_info=True)
        return src
    return dst


async def run_pipeline(meeting_id: str) -> None:
    settings = get_settings()
    storage = get_storage()
    factory = get_session_factory()

    async with factory() as session:
        meeting = await _get_meeting(session, meeting_id)
        if meeting is None:
            logger.error("pipeline.meeting_not_found", extra={"meeting_id": meeting_id})
            return

    # Conditionally transition to PROCESSING. If the meeting is not in a
    # runnable state (e.g., it's already READY because a test set it
    # manually, or a concurrent reprocess already started), abort.
    if not await _set_meeting_processing(meeting_id):
        logger.info(
            "pipeline.skipped_not_runnable",
            extra={"meeting_id": meeting_id},
        )
        return

    logger.info("pipeline.started", extra={"meeting_id": meeting_id})

    try:
        await _run_pipeline_inner(meeting_id, settings, storage)
    except asyncio.CancelledError:
        # The cancel endpoint has already marked the meeting as FAILED with
        # "Cancelled by user". Re-raise so the task is properly cancelled.
        logger.info("pipeline.cancelled", extra={"meeting_id": meeting_id})
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("pipeline.unhandled_error", extra={"meeting_id": meeting_id})
        await _set_meeting_failed(meeting_id, str(exc))
        return

    await _set_meeting_ready(meeting_id)
    logger.info("pipeline.ready", extra={"meeting_id": meeting_id})

    # Phase 4-7: chain the post-READY LLM/automation hooks (summary,
    # action items, Jira auto-push, embeddings, email). The logic lives
    # in ``_run_post_ready_hooks`` so the resume path
    # (``resume_pipeline``) can re-run only the hooks a restarted
    # meeting is still missing instead of duplicating the chain.
    await _run_post_ready_hooks(meeting_id, settings)

    logger.info("pipeline.completed", extra={"meeting_id": meeting_id})


async def _run_post_ready_hooks(
    meeting_id: str,
    settings,
    *,
    skip_summary: bool = False,
    skip_actions: bool = False,
) -> None:
    """Run the Phase 4-7 LLM/automation hooks for a READY meeting.

    Shared by the fresh-pipeline path (``run_pipeline``) and the
    restart-resume path (``resume_pipeline``). The ``skip_*`` flags let
    the resume path avoid re-doing work whose outputs already exist:

    - ``skip_summary``: a ``Summary`` row already exists (resume).
    - ``skip_actions``: a previous ``EXTRACT_ACTIONS`` run already
      SUCCEEDED (resume). Re-extracting would duplicate rows and
      re-send per-assignee emails.

    The Jira / embeddings / email hooks are idempotent by design
    (per-item ``JiraLink`` rows, ``_clear_existing_chunks`` before
    re-embedding, and the ``JobRun(EMAIL, SUCCESS)`` guard), so they
    run unconditionally when their pipeline flags are enabled.
    """
    factory = get_session_factory()

    # Phase 8: if this meeting was created from a live-meeting upload
    # (Dashboard platform buttons), map the detected speaker labels to
    # the meeting's participants so the transcript shows real names
    # instead of SPEAKER_00-style labels. Best-effort + idempotent:
    # only unmapped labels are touched, and a failure never blocks the
    # rest of the post-READY hooks.
    try:
        from app.services.live_meetings import auto_map_speakers_to_participants

        async with factory() as session:
            await auto_map_speakers_to_participants(session, meeting_id)
    except Exception:  # noqa: BLE001 - best-effort hook
        logger.warning(
            "pipeline.speaker_auto_map_failed",
            extra={"meeting_id": meeting_id},
        )

    async with factory() as session:
        has_segments = (
            await session.execute(
                select(TranscriptSegment.id)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .limit(1)
            )
        ).scalar_one_or_none() is not None

    summary_succeeded = False
    if settings.enable_summary_pipeline and has_segments and not skip_summary:
        async with factory() as session:
            meeting_row = await _get_meeting(session, meeting_id)
        if meeting_row is not None and meeting_row.status == MeetingStatus.READY:
            await _set_processing_stage(meeting_id, "GENERATING_SUMMARY")
            logger.info(
                "pipeline.summary.start", extra={"meeting_id": meeting_id}
            )
            try:
                await _run_summary_after_ready(meeting_id)
                summary_succeeded = True
                logger.info(
                    "pipeline.summary.done", extra={"meeting_id": meeting_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pipeline.summary_failed",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
        else:
            logger.warning(
                "pipeline.summary.skipped_not_ready",
                extra={"meeting_id": meeting_id},
            )
    else:
        logger.info(
            "pipeline.summary.skipped",
            extra={
                "meeting_id": meeting_id,
                "enabled": settings.enable_summary_pipeline,
                "has_segments": has_segments,
                "skip": skip_summary,
            },
        )

    action_items_succeeded = False
    if settings.enable_action_item_pipeline and has_segments and not skip_actions:
        async with factory() as session:
            meeting_row = await _get_meeting(session, meeting_id)
        if meeting_row is not None and meeting_row.status == MeetingStatus.READY:
            await _set_processing_stage(meeting_id, "EXTRACTING_ACTION_ITEMS")
            logger.info(
                "pipeline.actions.start", extra={"meeting_id": meeting_id}
            )
            try:
                await _run_action_items_after_summary(meeting_id)
                action_items_succeeded = True
                logger.info(
                    "pipeline.actions.done", extra={"meeting_id": meeting_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pipeline.action_items_failed",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
        else:
            logger.warning(
                "pipeline.actions.skipped_not_ready",
                extra={"meeting_id": meeting_id},
            )
    else:
        logger.info(
            "pipeline.actions.skipped",
            extra={
                "meeting_id": meeting_id,
                "enabled": settings.enable_action_item_pipeline,
                "has_segments": has_segments,
                "skip": skip_actions,
            },
        )

    # Phase 6 (FR-10): Jira auto-push. Runs when the flag is enabled and
    # the action-items hook produced items (or already exists on the
    # resume path — ``skip_actions`` means a previous run SUCCEEDED, so
    # the items may be sitting unpushed after a restart). The hook
    # itself is per-item idempotent (skips items with an existing
    # successful ``JiraLink`` and no-ops on "no open items").
    if settings.jira_auto_push and (action_items_succeeded or skip_actions):
        async with factory() as session:
            meeting_row = await _get_meeting(session, meeting_id)
        if meeting_row is not None and meeting_row.status == MeetingStatus.READY:
            await _set_processing_stage(meeting_id, "CREATING_JIRA_TICKETS")
            logger.info(
                "pipeline.jira.start", extra={"meeting_id": meeting_id}
            )
            try:
                await _run_jira_push_after_action_items(meeting_id)
                logger.info(
                    "pipeline.jira.done", extra={"meeting_id": meeting_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pipeline.jira_push_failed",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
        else:
            logger.warning(
                "pipeline.jira.skipped_not_ready",
                extra={"meeting_id": meeting_id},
            )
    else:
        logger.info(
            "pipeline.jira.skipped",
            extra={
                "meeting_id": meeting_id,
                "auto_push": settings.jira_auto_push,
                "actions_succeeded": action_items_succeeded,
            },
        )

    # Phase 7 (FR-21): embeddings. ``embed_meeting`` clears existing
    # chunks first, so re-running is safe. ``skip_summary`` means a
    # Summary row already exists (resume path), so indexing must still
    # run — a meeting interrupted after the summary but before the
    # embedding step would otherwise never get searchable chunks.
    if settings.enable_embeddings_pipeline and (summary_succeeded or skip_summary):
        async with factory() as session:
            meeting_row = await _get_meeting(session, meeting_id)
        if meeting_row is not None and meeting_row.status == MeetingStatus.READY:
            await _set_processing_stage(meeting_id, "INDEXING_FOR_SEARCH")
            logger.info(
                "pipeline.embeddings.start", extra={"meeting_id": meeting_id}
            )
            try:
                await _run_embeddings_after_summary(meeting_id)
                logger.info(
                    "pipeline.embeddings.done", extra={"meeting_id": meeting_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pipeline.embeddings_failed",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
        else:
            logger.warning(
                "pipeline.embeddings.skipped_not_ready",
                extra={"meeting_id": meeting_id},
            )
    else:
        logger.info(
            "pipeline.embeddings.skipped",
            extra={
                "meeting_id": meeting_id,
                "enabled": settings.enable_embeddings_pipeline,
                "summary_succeeded": summary_succeeded,
            },
        )

    # Automatic full-meeting summary email (idempotent via the
    # ``JobRun(EMAIL, SUCCESS)`` guard).
    if settings.email_auto_send:
        from app.services.meeting_email import send_meeting_summary_email

        async with factory() as session:
            meeting_row = await _get_meeting(session, meeting_id)
        if meeting_row is not None and meeting_row.status == MeetingStatus.READY:
            await _set_processing_stage(meeting_id, "SENDING_EMAIL")
            logger.info(
                "pipeline.email.start", extra={"meeting_id": meeting_id}
            )
            try:
                await send_meeting_summary_email(meeting_id)
                logger.info(
                    "pipeline.email.done", extra={"meeting_id": meeting_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "pipeline.auto_email_failed",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
            finally:
                # Clear the stage; the meeting is fully processed now.
                await _set_processing_stage(meeting_id, None)
        else:
            logger.warning(
                "pipeline.email.skipped_not_ready",
                extra={"meeting_id": meeting_id},
            )
    else:
        logger.info(
            "pipeline.email.skipped",
            extra={"meeting_id": meeting_id, "enabled": settings.email_auto_send},
        )

    # All post-READY hooks have finished (or been skipped); clear the
    # stage so the UI shows the meeting as fully processed instead of
    # hanging on the last hook's stage forever. Best-effort: if the
    # meeting was externally marked FAILED meanwhile, the write is a
    # no-op (``_set_processing_stage`` never touches FAILED rows).
    await _set_processing_stage(meeting_id, None)


async def resume_pipeline(meeting_id: str) -> None:
    """Resume a meeting whose pipeline was interrupted by a server restart.

    The pipeline runs as an in-process asyncio task, so a restart
    (crash / reload / deploy) kills any in-flight transcription or
    diarization. On startup the recovery logic calls this function for
    every meeting that was left in PROCESSING.

    Strategy
    --------
    - If transcript segments already exist, the expensive audio stages
      (transcription + diarization + segment storage) are DONE. We skip
      them and jump straight to the post-READY hooks, skipping the
      summary when a ``Summary`` row exists and the action-item
      extraction when a previous ``EXTRACT_ACTIONS`` run SUCCEEDED.
    - If no segments exist, the audio stages never completed (or were
      interrupted before the batch insert) — restart the full pipeline
      from scratch via :func:`run_pipeline`.

    The meeting is transitioned UPLOADED/FAILED → PROCESSING → READY
    using the same conditional updates as the fresh pipeline, so a
    concurrent reprocess / cancel keeps its usual semantics.
    """
    settings = get_settings()
    factory = get_session_factory()

    async with factory() as session:
        meeting = await _get_meeting(session, meeting_id)
        if meeting is None:
            logger.error(
                "pipeline.resume.meeting_not_found",
                extra={"meeting_id": meeting_id},
            )
            return
        has_segments = (
            await session.execute(
                select(TranscriptSegment.id)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .limit(1)
            )
        ).scalar_one_or_none() is not None
        summary_exists = (
            await session.execute(
                select(Summary.id).where(Summary.meeting_id == meeting_id).limit(1)
            )
        ).scalar_one_or_none() is not None
        actions_done = (
            await session.execute(
                select(JobRun.id)
                .where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EXTRACT_ACTIONS,
                    JobRun.status == JobStatus.SUCCESS,
                )
                .limit(1)
            )
        ).scalar_one_or_none() is not None

    if not has_segments:
        logger.info(
            "pipeline.resume.full_restart",
            extra={"meeting_id": meeting_id},
        )
        await run_pipeline(meeting_id)
        return

    # Transition back into PROCESSING (conditional update: only applies
    # from UPLOADED/FAILED). Then READY. The audio stages are already
    # done, so we never touch them again.
    if not await _set_meeting_processing(meeting_id):
        logger.info(
            "pipeline.resume.skipped_not_runnable",
            extra={"meeting_id": meeting_id},
        )
        return
    await _set_meeting_ready(meeting_id)
    logger.info(
        "pipeline.resume.ready",
        extra={
            "meeting_id": meeting_id,
            "summary_exists": summary_exists,
            "actions_done": actions_done,
        },
    )

    await _run_post_ready_hooks(
        meeting_id,
        settings,
        skip_summary=summary_exists,
        skip_actions=actions_done,
    )
    logger.info("pipeline.resume.done", extra={"meeting_id": meeting_id})


def _synthetic_speakers(
    segments: list, max_speakers: int = 8
) -> list[str]:
    """Assign plausible alternating speaker labels when diarization is
    unavailable.

    Uses two heuristics so continuous audio still gets varied labels
    (the old code produced all-``SPEAKER_00`` for meetings with no
    gaps):

    1. A pause longer than 1.5 s between consecutive segments advances
       the label to the NEXT speaker (classic turn-taking signal). This
       is a pure rotation ``(current + 1) % pool`` rather than a 0<->1
       toggle, so a meeting whose turns clearly involve more than two
       people surfaces ``SPEAKER_02``, ``SPEAKER_03``, ``SPEAKER_04``,
       ... instead of collapsing every turn back to SPEAKER_00/01.
    2. If a stretch of speech exceeds 45 s without a gap, force a
       speaker change so one label never dominates for minutes.

    Labels cycle through a configurable pool (default 8) instead of a
    hard-coded 3, so a meeting whose turn structure implies more
    participants can surface ``SPEAKER_03``, ``SPEAKER_04``, ... The pool
    is bounded (``DIARIZATION_SYNTHETIC_MAX_SPEAKERS``) to avoid absurd
    label growth. The rotation always stays in ``[0, pool-1]`` so a
    ``SPEAKER_-1`` label never appears on long meetings.

    NOTE: this is a *fallback* heuristic only used when pyannote
    diarization is unavailable. It reflects turn structure, not true
    speaker identity. When diarization is enabled the real
    ``SPEAKER_NN`` labels from pyannote are preserved verbatim and this
    function is never called.
    """
    labels: list[str] = []
    current = 0
    last_end = 0.0
    block_start = 0.0
    pool = max(1, int(max_speakers))
    for ts in segments:
        gap = ts.start - last_end
        if gap > 1.5:
            current = (current + 1) % pool
            block_start = ts.start
        elif (ts.start - block_start) > 45.0:
            current = (current + 1) % pool
            block_start = ts.start
        labels.append(f"SPEAKER_{current:02d}")
        last_end = ts.end
    return labels


def _diarization_budget(settings, processed_path: Path) -> float:
    """Wall-clock budget (seconds) for pyannote diarization.

    Fast mode (``DIARIZATION_MAX_WAIT`` > 0) caps the wait so long
    meetings reach READY quickly instead of blocking for the full
    ``DIARIZATION_TIMEOUT``. The cap is then tightened to pyannote's
    own expected CPU time: on a CPU-only box the 3.1 pipeline runs at
    roughly 0.15-0.4x realtime (i.e. ~2.5-6.7s of wall time per second
    of audio), so we grant ``audio_dur * 5.0 + 60s`` (generous load
    margin including model warmup + I/O). That gives SHORT and
    medium-length clips (where real diarization actually finishes on
    CPU) enough time. Long meetings still fall back to synthetic
    labels: pyannote cannot finish them inside any small budget
    anyway, and waiting past the cap is pure dead time.

    ``DIARIZATION_MAX_WAIT=0`` restores the legacy behavior exactly:
    the wait is bounded only by ``DIARIZATION_TIMEOUT`` (no adaptive
    tightening), for setups that deliberately want real pyannote
    labels even on long recordings.
    """
    budget = settings.diarization_timeout
    if settings.diarization_max_wait and settings.diarization_max_wait > 0:
        budget = min(budget, settings.diarization_max_wait)
        try:
            audio_dur = audio_duration(processed_path) or 0.0
        except Exception:  # noqa: BLE001 - best-effort probe
            audio_dur = 0.0
        if audio_dur > 0:
            budget = min(budget, audio_dur * 5.0 + 60.0)
    return budget


async def _run_pipeline_inner(meeting_id: str, settings, storage) -> None:
    factory = get_session_factory()

    async with factory() as session:
        meeting = await _get_meeting(session, meeting_id)
        if meeting is None:
            return
        audio_path = storage.absolute_path(meeting.storage_path)

    processed_path = storage.processed_dir / f"{meeting_id}.wav"
    # ffmpeg conversion is a blocking subprocess call; run it in a worker
    # thread so the asyncio event loop stays responsive while it runs.
    logger.info(
        "pipeline.preprocess.start",
        extra={"meeting_id": meeting_id, "src": str(audio_path)},
    )
    converted = await asyncio.to_thread(_ffmpeg_to_wav, audio_path, processed_path)
    if not converted:
        processed_path = await asyncio.to_thread(
            _fallback_processed, audio_path, processed_path
        )
        logger.warning(
            "pipeline.ffmpeg_unavailable",
            extra={"meeting_id": meeting_id, "path": str(processed_path)},
        )
    else:
        logger.info(
            "pipeline.preprocess.done",
            extra={"meeting_id": meeting_id, "path": str(processed_path)},
        )

    transcript_job_id = await _create_job_in_new_session(meeting_id, JobType.TRANSCRIBE)
    await _set_processing_stage(meeting_id, "TRANSCRIBING")
    logger.info(
        "pipeline.transcribe.start",
        extra={
            "meeting_id": meeting_id,
            "model": settings.whisper_model,
            "device": settings.whisper_device,
        },
    )

    if not whisper_is_available():
        error = "faster-whisper is not installed"
        logger.error("pipeline.whisper_missing", extra={"meeting_id": meeting_id})
        async with factory() as session:
            await _finish_job(session, transcript_job_id, success=False, error=error)
        await _set_meeting_failed(meeting_id, error)
        return

    diar_available = (
        settings.enable_diarization
        and diarization_is_available(settings.hf_token)
    )

    # Transcription (faster-whisper + CTranslate2) and diarization
    # (pyannote) are both CPU-bound and slow, and they are independent of
    # each other. Run them CONCURRENTLY in worker threads so the wall
    # clock is ``max(transcribe, diarize)`` instead of the sum. Both are
    # off the event loop, so the API stays responsive during processing.
    # Diarization is bounded by ``settings.diarization_timeout`` so a
    # slow/hung run can never hold the meeting in PROCESSING forever: on
    # timeout we fall back to synthetic speaker labels and the meeting
    # still reaches READY.
    diar_job_id: str | None = None
    diar_coro = None
    if diar_available:
        # Create the DIARIZE job up-front so its RUNNING state is visible
        # while the two jobs execute in parallel.
        diar_job_id = await _create_job_in_new_session(meeting_id, JobType.DIARIZE)
        # Fast-mode budget: pyannote on CPU runs at ~0.6x realtime, so a
        # 42-min recording would need ~70 min of CPU time.
        # ``_diarization_budget`` caps how long the pipeline waits before
        # falling back to synthetic speaker labels.
        diar_budget = _diarization_budget(settings, processed_path)
        diar_coro = asyncio.wait_for(
            asyncio.to_thread(diarize_file, processed_path, settings.hf_token),
            timeout=diar_budget,
        )
        await _set_processing_stage(meeting_id, "TRANSCRIBING_AND_DIARIZING")

    if diar_coro is not None and settings.transcribe_diarize_concurrent:
        # Opt-in concurrency (memory-heavy: medium whisper + pyannote
        # WavLM resident at once) — only safe on machines with plenty of
        # RAM. Wall clock is max(transcribe, diarize).
        transcribe_result, diar_result = await asyncio.gather(
            asyncio.to_thread(
                transcribe_file,
                processed_path,
                model_name=settings.whisper_model,
                device=settings.whisper_device,
            ),
            diar_coro,
            return_exceptions=True,
        )
    else:
        # Memory-safe default: transcribe first, then diarize. The two
        # model stacks are never resident at the same time, so an 8GB
        # laptop survives ``medium`` whisper + pyannote.
        try:
            transcribe_result = await asyncio.to_thread(
                transcribe_file,
                processed_path,
                model_name=settings.whisper_model,
                device=settings.whisper_device,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            transcribe_result = exc
        if diar_coro is not None:
            if isinstance(transcribe_result, BaseException):
                # Transcription failed — do not burn CPU on diarization.
                # The coroutine has not started yet (sequential mode), so
                # closing it prevents it from ever being scheduled.
                diar_coro.close()
                diar_result = None
            else:
                try:
                    # Memory-critical step: transcription is done, so drop the
                    # cached Whisper model and its heap BEFORE pyannote loads
                    # its own (segmentation + WavLM embedding) models. On 8GB
                    # CPU-only machines keeping ``medium`` Whisper resident
                    # while pyannote loads its stack exhausts system RAM and
                    # makes the diarization fail with
                    # ``mkl_malloc: failed to allocate memory``. This call
                    # runs in a worker thread (it invokes gc.collect()).
                    await asyncio.to_thread(release_whisper_model)
                    diar_result = await diar_coro
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    # Convert the exception to a return value so the
                    # existing ``isinstance(diar_result, asyncio.TimeoutError)``
                    # handler below can fall back to synthetic speaker labels
                    # instead of marking the meeting as FAILED.
                    diar_result = TimeoutError()
                except Exception as exc:  # noqa: BLE001
                    # Hard diarization failures (native OOM from numpy/torch,
                    # e.g. ``DiarizationUnavailableError: Diarization failed:
                    # RuntimeError: mkl_malloc: failed to allocate memory``)
                    # must NOT fail the whole meeting. The opt-in CONCURRENT
                    # path above gets this degradation for free via
                    # ``return_exceptions=True``; mirror that here so the
                    # stage is skipped (DIARIZE JobRun FAILED with a SKIPPED
                    # note) and the transcript falls back to synthetic
                    # speaker labels while the meeting still reaches READY.
                    logger.warning(
                        "pipeline.diarize_error",
                        extra={
                            "meeting_id": meeting_id,
                            "error": f"{exc.__class__.__name__}: {exc}",
                            **memory_diagnostics(),
                        },
                    )
                    diar_result = exc
        else:
            diar_result = None

    # --- Transcription outcome ---
    if isinstance(transcribe_result, BaseException):
        error = str(transcribe_result)
        logger.error(
            "pipeline.transcribe_failed",
            extra={"meeting_id": meeting_id, "error": error},
        )
        async with factory() as session:
            await _finish_job(session, transcript_job_id, success=False, error=error)
        if diar_job_id is not None:
            async with factory() as session:
                await _finish_job(
                    session,
                    diar_job_id,
                    success=False,
                    error=f"SKIPPED: transcription failed ({error})",
                )
        await _set_meeting_failed(meeting_id, error)
        return

    result = transcribe_result
    async with factory() as session:
        await _finish_job(session, transcript_job_id, success=True)
    logger.info(
        "pipeline.transcribe.done",
        extra={
            "meeting_id": meeting_id,
            "segments": len(result.segments),
            "language": result.language,
        },
    )

    # --- Diarization outcome ---
    diar_segments: list = []
    if diar_job_id is not None:
        if isinstance(diar_result, asyncio.TimeoutError):
            diar_budget = _diarization_budget(settings, processed_path)
            logger.warning(
                "pipeline.diarize_timeout",
                extra={
                    "meeting_id": meeting_id,
                    "timeout_s": diar_budget,
                    **memory_diagnostics(),
                },
            )
            error = (
                "SKIPPED: diarization exceeded "
                f"{diar_budget:.0f}s timeout"
            )
            async with factory() as session:
                await _finish_job(session, diar_job_id, success=False, error=error)
        elif isinstance(diar_result, BaseException):
            logger.warning(
                "pipeline.diarize_unavailable",
                extra={
                    "error": str(diar_result),
                    "error_type": type(diar_result).__name__,
                    **memory_diagnostics(),
                },
            )
            error = f"SKIPPED: {diar_result}"
            async with factory() as session:
                await _finish_job(session, diar_job_id, success=False, error=error)
        else:
            diar_segments = diar_result.segments
            async with factory() as session:
                await _finish_job(session, diar_job_id, success=True)
            logger.info(
                "pipeline.diarize.done",
                extra={"meeting_id": meeting_id, "segments": len(diar_segments)},
            )
    else:
        diar_job_id = await _create_job_in_new_session(meeting_id, JobType.DIARIZE)
        async with factory() as session:
            await _finish_job(
                session,
                diar_job_id,
                success=False,
                error="SKIPPED: diarization disabled or HF_TOKEN missing",
            )
        logger.warning(
            "pipeline.diarize_skipped",
            extra={"meeting_id": meeting_id},
        )


    # --- Replace the meeting's transcript segments ---
    async with factory() as session:
        existing = (
            await session.execute(
                select(TranscriptSegment).where(
                    TranscriptSegment.meeting_id == meeting_id
                )
            )
        ).scalars().all()
        for seg in existing:
            await session.delete(seg)
        await session.commit()

    # Build the final (speaker_label, start, end, text, confidence) rows.
    #
    # 1. Real diarization + word timestamps: split each whisper segment
    #    at speaker boundaries (Teams-like rows).
    # 2. Real diarization without word data: one label per segment via
    #    max temporal overlap.
    # 3. No diarization: synthetic alternating labels (pause-based +
    #    time-based fallback) instead of assigning everything to
    #    SPEAKER_00.
    if diar_segments:
        has_words = any(getattr(ts, "words", None) for ts in result.segments)
        if has_words:
            speaker_segments = split_segments_by_speaker(
                result.segments, diar_segments
            )
            rows = [
                (s.speaker_label, s.start, s.end, s.text, s.confidence)
                for s in speaker_segments
            ]
        else:
            rows = [
                (
                    assign_speaker(ts.start, ts.end, diar_segments),
                    ts.start,
                    ts.end,
                                        ts.text,
                    ts.confidence,
                )
                for ts in result.segments
            ]
    else:
        synthetic_speakers = _synthetic_speakers(
            result.segments, settings.diarization_synthetic_max_speakers
        )
        logger.info(
            "pipeline.diarization.synthetic",
            extra={
                "meeting_id": meeting_id,
                "segments": len(result.segments),
                "unique_speakers": len(set(synthetic_speakers)),
                "speakers": ",".join(sorted(set(synthetic_speakers))),
            },
        )
        rows = [
            (
                synthetic_speakers[idx],
                ts.start,
                ts.end,
                ts.text,
                ts.confidence,
            )
            for idx, ts in enumerate(result.segments)
        ]

    # Batch-insert all segments in a SINGLE transaction. The old code
    # committed once per segment (N commits for N segments), which is a
    # significant wall-clock cost on SQLite/Postgres for long meetings.
    async with factory() as session:
        for label, start, end, text, confidence in rows:
            session.add(
                TranscriptSegment(
                    meeting_id=meeting_id,
                    speaker_label=label,
                    start_time=start,
                    end_time=end,
                    text=text,
                    confidence=confidence,
                )
            )
        await session.commit()

    async with factory() as session:
        meeting = await _get_meeting(session, meeting_id)
        if meeting is not None:
            meeting.language = result.language
            meeting.duration_seconds = result.duration or meeting.duration_seconds
            await session.commit()
    logger.info(
        "pipeline.segments.stored",
        extra={"meeting_id": meeting_id, "count": len(rows)},
    )


async def _create_job_in_new_session(meeting_id: str, job_type: JobType) -> str:
    factory = get_session_factory()
    async with factory() as session:
        return await _create_job(session, meeting_id, job_type)


async def _run_summary_after_ready(meeting_id: str) -> None:
    """Phase 4 (FR-8): generate the LLM summary in its own transaction.

    The summary write is isolated from the meeting-status update so a
    malformed-output fallback (or an Ollama outage) does not undo the
    ``READY`` transition. The service writes its own
    ``JobRun(SUMMARIZE)`` audit row.

    The function does not catch :class:`OllamaUnavailable`; the service
    already records a FAILED ``JobRun`` before re-raising, and the
    pipeline logs the failure but keeps the meeting ``READY``.
    """
    # Imported here to avoid a circular import at module load time
    # (services.summarize imports from services.llm which is fine; the
    # concern is keeping the dependency graph obvious to readers).
    from app.services.summarize import generate_summary

    try:
        await generate_summary(meeting_id)
    except Exception:
        # ``generate_summary`` already writes a JobRun(SUMMARIZE, FAILED)
        # for the Ollama-unavailable path. For any other unexpected
        # error, the caller (``run_pipeline``) logs the exception and
        # the meeting is left as ``READY``.
        raise


async def _run_action_items_after_summary(meeting_id: str) -> None:
    """Phase 5 (FR-9): extract LLM action items, then dispatch the
    per-assignee email hook.

    Order:
    1. Run :func:`app.services.action_items.extract_action_items` in
       its own transaction. The service handles all retry / malformed
       / Ollama-unavailable semantics and writes a JobRun audit row.
    2. Run :func:`app.services.notifications.send_per_assignee_emails`
       to dispatch the per-assignee notifications (FR-16). This
       function is a NO-OP if no action items have a resolved
       ``owner_id``; it isolates SMTP failures per-recipient so a
       single bad address does not block the rest.

    Both steps are best-effort: a failure in either does not roll back
    the meeting's ``READY`` state (the pipeline swallows the
    exception and the meeting stays useful for the user).
    """
    # Imports are local to avoid circular-import warnings at module
    # load time and to keep the dependency graph obvious.
    from app.services.action_items import extract_action_items
    from app.services.notifications import send_per_assignee_emails

    try:
        await extract_action_items(meeting_id)
    except Exception:
        # ``extract_action_items`` already records a FAILED JobRun for
        # the Ollama-unavailable path. Any other exception is
        # unexpected; the pipeline caller logs the failure and the
        # meeting is left as ``READY``.
        raise

    # Per-assignee email dispatch. The hook itself isolates
    # per-recipient SMTP failures; we let any unexpected error
    # surface so the pipeline's outer try/except can log it.
    await send_per_assignee_emails(meeting_id)


async def _run_jira_push_after_action_items(meeting_id: str) -> None:
    """Phase 6 (FR-10): auto-push the meeting's ``OPEN`` action items
    to Jira.

    Order
    -----
    1. Check the credentials via :func:`is_configured`. If absent,
       write a SKIPPED ``JobRun(JIRA, FAILED, "SKIPPED: Jira not
       configured")`` and return.
    2. Load the meeting's ``OPEN`` action items with no successful
       ``JiraLink``.
    3. For each item, call :func:`JiraClient.create_issue` in a
       per-item try/except. On success, write a ``JiraLink`` row. On
       :class:`JiraAPIError` (or any other exception), record the
       error on a ``JiraLink`` row and continue with the rest.

    A FAILED ``JobRun(JIRA)`` is written if no items could be
    pushed (e.g. all items already had successful ``JiraLink`` rows,
    or every push failed). A SUCCESS ``JobRun(JIRA)`` is written on
    a successful push of at least one item.

    Per-item failures are isolated (parity with the Phase 2
    per-recipient SMTP isolation pattern). A failure in one item
    never crashes the batch.
    """
    # Local imports to avoid the circular import chain at module
    # load time (services.jira imports app.models, which the pipeline
    # also uses).
    from app.services.jira import JiraAPIError, JiraClient, is_configured

    factory = get_session_factory()
    now = datetime.utcnow()

    if not is_configured():
        await _record_jira_job(
            meeting_id,
            JobStatus.FAILED,
            "SKIPPED: Jira not configured",
        )
        logger.info(
            "pipeline.jira_skipped_not_configured",
            extra={"meeting_id": meeting_id},
        )
        return

    # Load the meeting's ``OPEN`` action items. The query is
    # intentionally a single round-trip; the caller already
    # knows the meeting is READY.
    async with factory() as session:
        items = (
            await session.execute(
                select(ActionItem).where(
                    ActionItem.meeting_id == meeting_id,
                    ActionItem.status == ActionItemStatus.OPEN,
                )
            )
        ).scalars().all()

        if not items:
            await _record_jira_job(
                meeting_id,
                JobStatus.SUCCESS,
                "No open action items to push.",
            )
            return

        # Load existing JiraLink rows for the meeting in a single
        # query so we can skip items that are already pushed.
        existing_links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
        existing_by_item = {
            link.action_item_id: link for link in existing_links
        }

        client = JiraClient()
        pushed = 0
        failed = 0
        for item in items:
            existing = existing_by_item.get(item.id)
            if (
                existing is not None
                and not existing.error_message
                and existing.jira_key
            ):
                # Already pushed successfully — skip.
                continue

            try:
                jira_key, jira_url = await client.create_issue(item)
            except JiraAPIError as exc:
                failed += 1
                logger.warning(
                    "pipeline.jira_item_failed",
                    extra={
                        "meeting_id": meeting_id,
                        "action_item_id": item.id,
                        "status_code": exc.status_code,
                        "error": exc.response_text,
                    },
                )
                error_text = (
                    f"Jira API error {exc.status_code}: "
                    f"{exc.response_text[:200]}"
                )
                if existing is not None:
                    existing.error_message = error_text
                    existing.jira_key = ""
                    existing.jira_url = ""
                else:
                    session.add(
                        JiraLink(
                            id=str(uuid.uuid4()),
                            action_item_id=item.id,
                            meeting_id=meeting_id,
                            jira_key="",
                            jira_url="",
                            created_at=now,
                            error_message=error_text,
                        )
                    )
                continue
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.exception(
                    "pipeline.jira_item_unexpected_error",
                    extra={
                        "meeting_id": meeting_id,
                        "action_item_id": item.id,
                        "error": str(exc),
                    },
                )
                error_text = (
                    f"Unexpected error: {exc.__class__.__name__}: {exc}"
                )[:2000]
                if existing is not None:
                    existing.error_message = error_text
                    existing.jira_key = ""
                    existing.jira_url = ""
                else:
                    session.add(
                        JiraLink(
                            id=str(uuid.uuid4()),
                            action_item_id=item.id,
                            meeting_id=meeting_id,
                            jira_key="",
                            jira_url="",
                            created_at=now,
                            error_message=error_text,
                        )
                    )
                continue

            # Success — write/update the JiraLink row.
            pushed += 1
            if existing is not None:
                existing.jira_key = jira_key
                existing.jira_url = jira_url
                existing.error_message = None
                existing.created_at = now
            else:
                session.add(
                    JiraLink(
                        id=str(uuid.uuid4()),
                        action_item_id=item.id,
                        meeting_id=meeting_id,
                        jira_key=jira_key,
                        jira_url=jira_url,
                        created_at=now,
                        error_message=None,
                    )
                )

        await session.commit()

    if pushed == 0 and failed == 0:
        # Nothing to do (all items already pushed). Treat as success.
        await _record_jira_job(
            meeting_id,
            JobStatus.SUCCESS,
            "All action items already had Jira links.",
        )
    elif pushed == 0 and failed > 0:
        await _record_jira_job(
            meeting_id,
            JobStatus.FAILED,
            f"All {failed} push attempts failed.",
        )
    else:
        await _record_jira_job(
            meeting_id,
            JobStatus.SUCCESS,
            f"Pushed {pushed} item(s); {failed} failed.",
        )


async def _record_jira_job(
    meeting_id: str,
    status_value: JobStatus,
    error: str | None,
) -> None:
    """Write a ``JobRun(JIRA)`` audit row in its own session.

    Mirrors the ``_record_extract_job`` helper in
    :mod:`app.services.action_items` — best-effort, swallows
    exceptions so the audit path never breaks the caller.
    """
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.JIRA,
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
                "pipeline.jira_audit_failed",
                extra={"meeting_id": meeting_id},
            )


_pipeline_semaphore: asyncio.Semaphore | None = None


def _get_pipeline_semaphore() -> asyncio.Semaphore:
    """Return the process-wide pipeline concurrency limiter.

    Lazily created (a paused semaphore can't be awaited until a loop is
    running) and sized from ``get_settings().max_concurrent_pipelines`` so
    it can be tuned via ``MAX_CONCURRENT_PIPELINES`` (default 4). The same
    semaphore instance is shared by every ``start_pipeline_background``
    call, which is what bounds the total number of simultaneous pipelines.
    """
    global _pipeline_semaphore
    if _pipeline_semaphore is None:
        from app.config import get_settings

        _pipeline_semaphore = asyncio.Semaphore(
            get_settings().max_concurrent_pipelines
        )
    return _pipeline_semaphore


def start_pipeline_background(
    meeting_id: str, *, resume: bool = False
) -> asyncio.Task:
    """Create an asyncio task for the pipeline and register it in the global
    JobRegistry so it can be cancelled via the reprocess endpoint (NFR-2).

    When ``resume=True`` the task runs :func:`resume_pipeline` instead of
    :func:`run_pipeline` — used by the startup recovery for meetings
    interrupted by a server restart. Resume skips the expensive audio
    stages when their outputs already exist.

    Any exception that escapes the pipeline coroutine is logged here
    (with a full traceback) so a failing stage is never silently
    swallowed by the event loop's task exception handler — the whole
    point of the pipeline's per-stage logging is to make the exact
    failing step visible in the logs.

    Concurrency: each call already becomes its own asyncio task, so
    several uploads CAN process at once. But the CPU/RAM-heavy stages
    (transcription, embeddings) share one or two big model stacks, so an
    unbounded run of simultaneous pipelines races them and the newer
    uploads fail. A module-level :class:`asyncio.Semaphore` (sized by
    ``settings.max_concurrent_pipelines``, default 4) bounds how many
    pipelines run at the same instant — the rest WAIT for a free slot
    instead of failing. Combined with the per-model thread lock in
    ``transcribe.py``, up to ~3-5 meetings can process together safely.
    """
    from app.services.job_registry import get_registry

    registry = get_registry()
    semaphore = _get_pipeline_semaphore()

    async def _runner() -> None:
        # Wait for a free concurrency slot. Extra uploads queue here and
        # resume naturally; they are never marked FAILED for racing the
        # shared Whisper model. This is bounded by ``max_concurrent_pipelines``.
        await semaphore.acquire()
        try:
            try:
                if resume:
                    await resume_pipeline(meeting_id)
                else:
                    await run_pipeline(meeting_id)
            except asyncio.CancelledError:
                # Cancellation is expected (the cancel endpoint already
                # marked the meeting FAILED). Re-raise so the task ends
                # as cancelled, but nothing needs to be logged.
                raise
            except Exception as exc:  # noqa: BLE001 - must surface stage failures
                logger.exception(
                    "pipeline.task_error",
                    extra={"meeting_id": meeting_id, "error": str(exc)},
                )
                # Best-effort: make the failure visible on the meeting row
                # if it is still in a pipeline-owned state (PROCESSING).
                try:
                    await _set_meeting_failed(meeting_id, str(exc))
                except Exception:  # pragma: no cover - audit is best-effort
                    logger.exception(
                        "pipeline.task_error_failed_marking",
                        extra={"meeting_id": meeting_id},
                    )
        finally:
            semaphore.release()
            registry.unregister(meeting_id)

    task = asyncio.create_task(_runner())
    registry.register(meeting_id, task)
    return task


# ---------------------------------------------------------------------------
# Phase 7: embeddings hook
# ---------------------------------------------------------------------------


async def _run_embeddings_after_summary(meeting_id: str) -> None:
    """Phase 7 (FR-21): build + embed chunks for the meeting.

    The function delegates to :func:`app.services.embeddings.embed_meeting`.
    The service handles all error semantics:

    - Missing ``sentence-transformers`` library → returns 0 chunks
      and records a SKIPPED ``JobRun(EMBED, FAILED)``.
    - Model load failure (network) →
      ``EmbeddingUnavailable`` is raised; the service has already
      written a FAILED ``JobRun(EMBED)`` and the caller (this
      function) just re-raises so the pipeline's outer try/except
      can log the warning.
    - Per-chunk persistence failure → the service logs the failure
      and continues with the rest; a SUCCESS ``JobRun`` is written
      if at least one chunk was created.
    - No chunks (empty transcript + no summary) → SUCCESS with
      "No chunks to embed."

    The function never returns a value; the pipeline caller only
    cares about the side effects (rows + ChromaDB + JobRun).
    """
    from app.services.embeddings import embed_meeting

    await embed_meeting(meeting_id)
