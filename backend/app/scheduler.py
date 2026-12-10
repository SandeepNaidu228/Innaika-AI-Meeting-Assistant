"""APScheduler wiring (Phase 3, FR-18/19/20 + FR-22 graceful fallback).

The scheduler registers six polling jobs:

- ``zoom_poll_recordings``  every ``ZOOM_POLL_INTERVAL_MIN`` minutes
- ``zoom_detect_meetings``  every ``ZOOM_POLL_INTERVAL_MIN`` minutes
- ``teams_poll_recordings`` every ``TEAMS_POLL_INTERVAL_MIN`` minutes
- ``teams_detect_meetings`` every ``TEAMS_POLL_INTERVAL_MIN`` minutes
- ``meet_poll_recordings``  every ``GOOGLE_MEET_POLL_INTERVAL_MIN`` minutes
- ``meet_detect_meetings``  every ``GOOGLE_MEET_POLL_INTERVAL_MIN`` minutes

(The ``*_detect_meetings`` jobs surface ended real platform meetings as
live meetings so the user can upload the recording manually.)

Each poll job:
1. Checks ``is_configured()``. If False, writes a FAILED
   ``JobRun(<POLL_TYPE>, "SKIPPED: <platform> not configured")`` and
   returns.
2. Calls the platform's ``poll_and_import()`` helper, which lists
   recordings and imports the unseen ones (idempotent: a Meeting
   with the same ``external_recording_id`` + ``external_source`` is
   skipped).

The scheduler is started/stopped by the FastAPI lifespan in
``app.main``. Tests can drive the jobs directly via
:func:`run_zoom_poll`, :func:`run_teams_poll`, :func:`run_meet_poll`,
:func:`run_zoom_detect`, :func:`run_teams_detect`, :func:`run_meet_detect`.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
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
from app.services.integrations import google_meet as meet_service
from app.services.integrations import teams as teams_service
from app.services.integrations import zoom as zoom_service
from app.services.job_registry import get_registry

logger = logging.getLogger("ama.scheduler")

_scheduler: AsyncIOScheduler | None = None

# When true, the scheduler is suppressed (used in tests).
_disabled = False


def is_disabled() -> bool:
    return _disabled or os.getenv("DISABLE_SCHEDULER", "").lower() in {"1", "true", "yes"}


def set_disabled(value: bool) -> None:
    global _disabled
    _disabled = value


# ---------------------------------------------------------------------------
# Job functions
# ---------------------------------------------------------------------------


async def run_zoom_poll() -> list[Any]:
    return await zoom_service.poll_and_import()


async def run_zoom_detect() -> list[Any]:
    """Detect ended real Zoom meetings and surface them as live meetings.

    Real meetings the user held in the Zoom app appear on the Dashboard
    (with meeting id + details) so the recording can be uploaded
    manually. Returns the newly detected meetings.
    """
    from app.services.live_meetings import detect_ended_meetings

    factory = get_session_factory()
    async with factory() as session:
        return await detect_ended_meetings(session, platform="zoom")


async def run_teams_detect() -> list[Any]:
    """Detect ended real Teams meetings (Graph call records) and surface
    them as live meetings. Returns the newly detected meetings."""
    from app.services.live_meetings import detect_ended_meetings

    factory = get_session_factory()
    async with factory() as session:
        return await detect_ended_meetings(session, platform="teams")


async def run_meet_detect() -> list[Any]:
    """Detect ended real Google Meet conferences and surface them as live
    meetings. Returns the newly detected meetings."""
    from app.services.live_meetings import detect_ended_meetings

    factory = get_session_factory()
    async with factory() as session:
        return await detect_ended_meetings(session, platform="google_meet")


async def run_teams_poll() -> list[Any]:
    return await teams_service.poll_and_import()


async def run_meet_poll() -> list[Any]:
    return await meet_service.poll_and_import()


async def _extractor_succeeded(session, meeting_id: str) -> bool:
    """Return True iff a previous ``EXTRACT_ACTIONS`` run ever SUCCEEDED
    for the meeting. Used to avoid re-extracting (and re-sending the
    per-assignee emails) on every scheduler tick."""
    row = (
        await session.execute(
            select(JobRun.id)
            .where(
                JobRun.meeting_id == meeting_id,
                JobRun.job_type == JobType.EXTRACT_ACTIONS,
                JobRun.status == JobStatus.SUCCESS,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def _latest_llm_attempt(session, meeting_id: str) -> JobRun | None:
    """Return the most recent SUMMARIZE / EXTRACT_ACTIONS job run for the
    meeting (used as the cooldown clock for the auto-finalize retry)."""
    return (
        await session.execute(
            select(JobRun)
            .where(
                JobRun.meeting_id == meeting_id,
                JobRun.job_type.in_(
                    [JobType.SUMMARIZE, JobType.EXTRACT_ACTIONS]
                ),
            )
            .order_by(
                JobRun.started_at.desc().nulls_last(),
                JobRun.finished_at.desc().nulls_last(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def _run_hook_bounded(hook, meeting_id: str, budget: float) -> None:
    """Run one LLM hook under a hard wall-clock budget.

    The Ollama client's httpx read timeout normally bounds a single call,
    but a wedged Ollama can keep a request pending well past it — and
    because the auto-finalize job uses ``max_instances=1``, one hung call
    would block every later retry tick. ``asyncio.wait_for`` guarantees
    the job always makes progress.

    ``budget`` must exceed the LLM's own timeout so legitimate slow
    generations are not killed early.
    """
    await asyncio.wait_for(hook(meeting_id), timeout=budget)


async def run_auto_finalize() -> list[str]:
    """Automatically generate summaries + action items for READY meetings
    that are still missing them.

    The pipeline attempts the LLM hooks once when a meeting reaches
    ``READY``. If Ollama is temporarily unavailable or too slow at that
    moment (e.g. the model is still being pulled), the meeting stays
    ``READY`` but has no summary / action items. This job periodically
    re-attempts those meetings so the outputs appear automatically once
    Ollama is back — no manual "Generate Summary" click required.

    Guardrails
    ----------
    - Only ``READY`` meetings are considered.
    - The summary is only (re)generated when no ``Summary`` row exists.
    - Action items are only extracted when no previous
      ``EXTRACT_ACTIONS`` run ever SUCCEEDED (avoids duplicate rows and
      re-sent per-assignee emails).
    - Cooldown: a meeting is skipped when its most recent SUMMARIZE /
      EXTRACT_ACTIONS attempt finished within ``AUTO_FINALIZE_RETRY_MIN``
      minutes, so a down Ollama is not hammered on every tick.
    - Meetings with an in-flight pipeline task are skipped.

    Returns the list of meeting ids that were processed this tick.
    """
    settings = get_settings()
    if not settings.enable_auto_finalize:
        return []

    factory = get_session_factory()
    registry = get_registry()
    cooldown = timedelta(minutes=settings.auto_finalize_retry_min)
    processed: list[str] = []

    # Hard cap on the total wall-clock time of one tick. Each hook is
    # already bounded individually (``_run_hook_bounded`` + the LLM
    # client's own ``asyncio.wait_for``), but a pathological sequence of
    # meetings must not be able to monopolise the retry loop forever —
    # remaining meetings simply wait for the next tick.
    loop = asyncio.get_running_loop()
    tick_budget = 2.0 * (settings.ollama_timeout + 30.0)
    tick_deadline = loop.time() + tick_budget

    # Local imports keep the scheduler's module-level dependency graph
    # light and avoid a pipeline <-> scheduler import cycle at load time.
    from app.pipeline import (
        _run_action_items_after_summary,
        _run_summary_after_ready,
    )
    from app.services.meeting_email import send_meeting_summary_email

    async with factory() as session:
        meetings = (
            await session.execute(
                select(Meeting).where(Meeting.status == MeetingStatus.READY)
            )
        ).scalars().all()

        meeting_ids = [m.id for m in meetings]
        summary_ids: set[str] = set()
        if meeting_ids:
            summary_ids = set(
                (
                    await session.execute(
                        select(Summary.meeting_id).where(
                            Summary.meeting_id.in_(meeting_ids)
                        )
                    )
                ).scalars().all()
            )

        for meeting in meetings:
            if loop.time() > tick_deadline:
                logger.warning(
                    "auto_finalize.tick_budget_exceeded",
                    extra={"processed": len(processed)},
                )
                break
            if registry.is_running(meeting.id):
                continue

            # A READY meeting with no transcript segments (e.g. silent
            # audio) has nothing to summarize or extract — skip it so we
            # don't waste an LLM call on an empty transcript.
            has_segments = (
                await session.execute(
                    select(TranscriptSegment.id)
                    .where(TranscriptSegment.meeting_id == meeting.id)
                    .limit(1)
                )
            ).scalar_one_or_none() is not None
            if not has_segments:
                continue

            needs_summary = (
                settings.enable_summary_pipeline
                and meeting.id not in summary_ids
            )
            needs_actions = (
                settings.enable_action_item_pipeline
                and not await _extractor_succeeded(session, meeting.id)
            )
            if not needs_summary and not needs_actions:
                continue

            # Cooldown: the pipeline (or a previous tick) may have just
            # attempted the LLM steps; wait for the next tick. ``now``
            # is evaluated here (not at tick start) so a hook that
            # finished DURING this tick — i.e. after the tick began —
            # is measured correctly. Capturing ``now`` once at tick
            # start made ``now - finished_at`` negative for anything
            # completed mid-tick, which is < cooldown and therefore
            # skipped the meeting's remaining hooks every tick.
            last_attempt = await _latest_llm_attempt(session, meeting.id)
            if (
                last_attempt is not None
                and last_attempt.finished_at is not None
                and (datetime.utcnow() - last_attempt.finished_at) < cooldown
            ):
                continue

            # A defensive hard cap per LLM hook so a wedged Ollama call
            # can never block the whole retry job (see
            # :func:`_run_hook_bounded`). The budget exceeds the LLM's own
            # timeout so legitimate slow generations are not cut short.
            hook_budget = settings.ollama_timeout + 30.0
            if needs_summary:
                try:
                    await _run_hook_bounded(
                        _run_summary_after_ready, meeting.id, hook_budget
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "auto_finalize.summary_failed",
                        extra={"meeting_id": meeting.id, "error": str(exc)},
                    )
            if needs_actions:
                try:
                    await _run_hook_bounded(
                        _run_action_items_after_summary, meeting.id, hook_budget
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "auto_finalize.action_items_failed",
                        extra={"meeting_id": meeting.id, "error": str(exc)},
                    )

            # Email backstop: if this tick produced a summary (the hook
            # above succeeded), deliver the automatic digest email now.
            # The hook is idempotent and self-guarded — it skips meetings
            # already emailed, meetings with no recipients, and meetings
            # whose summary is still missing (recording a FAILED JobRun
            # so a later tick retries). This closes the gap where the
            # pipeline emailed a meeting before the summary existed, so
            # the recipient never got a "No meeting summary available."
            # digest and the corrected one is sent automatically.
            if settings.email_auto_send:
                try:
                    await send_meeting_summary_email(meeting.id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "auto_finalize.email_failed",
                        extra={"meeting_id": meeting.id, "error": str(exc)},
                    )
            processed.append(meeting.id)

    if processed:
        logger.info(
            "auto_finalize.processed",
            extra={"meeting_ids": processed},
        )
    return processed


# ---------------------------------------------------------------------------
# Scheduler lifecycle
# ---------------------------------------------------------------------------


def _make_scheduler() -> AsyncIOScheduler:
    settings = get_settings()
    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        run_zoom_poll,
        trigger=IntervalTrigger(minutes=settings.zoom_poll_interval_min),
        id="zoom_poll_recordings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_zoom_detect,
        trigger=IntervalTrigger(minutes=settings.zoom_poll_interval_min),
        id="zoom_detect_meetings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_teams_poll,
        trigger=IntervalTrigger(minutes=settings.teams_poll_interval_min),
        id="teams_poll_recordings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_teams_detect,
        trigger=IntervalTrigger(minutes=settings.teams_poll_interval_min),
        id="teams_detect_meetings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_meet_poll,
        trigger=IntervalTrigger(minutes=settings.google_meet_poll_interval_min),
        id="meet_poll_recordings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_meet_detect,
        trigger=IntervalTrigger(minutes=settings.google_meet_poll_interval_min),
        id="meet_detect_meetings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Auto-finalize: retry the LLM summary + action-item hooks for
    # READY meetings that are still missing them (e.g. Ollama was down
    # when the pipeline finished).
    scheduler.add_job(
        run_auto_finalize,
        trigger=IntervalTrigger(minutes=settings.auto_finalize_interval_min),
        id="auto_finalize_meetings",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    return scheduler


def start_scheduler() -> AsyncIOScheduler | None:
    """Start the global scheduler. Returns the scheduler (or ``None``
    when the scheduler is disabled). Idempotent: a second call returns
    the existing instance.
    """
    global _scheduler
    if is_disabled():
        logger.info("scheduler.disabled")
        return None
    if _scheduler is not None:
        return _scheduler
    _scheduler = _make_scheduler()
    try:
        _scheduler.start()
        logger.info("scheduler.started")
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("scheduler.start_failed", extra={"error": str(exc)})
        _scheduler = None
    return _scheduler


def get_scheduler() -> AsyncIOScheduler | None:
    return _scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # pragma: no cover - defensive
            logger.exception("scheduler.stop_failed")
        _scheduler = None
        logger.info("scheduler.stopped")


async def shutdown_scheduler() -> None:
    """Await-friendly wrapper used by the FastAPI lifespan."""
    stop_scheduler()
