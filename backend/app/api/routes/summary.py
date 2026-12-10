"""FR-8: Meeting Summary HTTP surface (LLM, Ollama / Llama3).

Endpoints
---------
- ``GET  /api/meetings/{id}/summary``           → 200 / 404 / 409
- ``POST /api/meetings/{id}/summary/regenerate`` → 200 / 409 / 503

The 409 is returned when the meeting is not ``READY`` (the LLM cannot
summarize an unfinished transcript). The 503 is returned when Ollama
is unreachable at the time of the regenerate request.

Generation runs through the same ``JobRegistry`` +
``asyncio.create_task`` pattern as :func:`app.pipeline.start_pipeline_background`,
so a future ``POST /api/meetings/{id}/reprocess?cancel=true`` would be
able to cancel it. The route awaits the task to completion before
returning so the client receives the freshly-persisted row in the
response (rather than polling).
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.config import get_settings
from app.db import get_db
from app.models import Meeting, MeetingStatus, Summary
from app.schemas.summary import SummaryRead
from app.services.job_registry import get_registry
from app.services.llm import OllamaUnavailable, get_llm_client
from app.services.summarize import generate_summary

logger = logging.getLogger("ama.routes.summary")

router = APIRouter(prefix="/api/meetings", tags=["summary"])


def _ensure_meeting_ready(meeting: Meeting) -> None:
    """Raise 409 ``MEETING_NOT_READY`` if the meeting is not ``READY``."""
    if meeting.status != MeetingStatus.READY:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "MEETING_NOT_READY",
                "message": (
                    f"Meeting is in status {meeting.status.value}, not READY"
                ),
                "details": {"status": meeting.status.value},
            },
        )


async def _load_summary(
    session: AsyncSession, meeting_id: str
) -> Summary | None:
    return (
        await session.execute(
            select(Summary).where(Summary.meeting_id == meeting_id)
        )
    ).scalar_one_or_none()


@router.get("/{meeting_id}/summary", response_model=SummaryRead)
async def get_summary(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> SummaryRead:
    """Return the persisted ``Summary`` row for the meeting.

    - 200 with the Summary row.
    - 404 ``SUMMARY_NOT_FOUND`` if no summary exists yet.
    - 409 ``MEETING_NOT_READY`` if the meeting is not READY (so the
      client gets a deterministic error instead of a misleading 404
      that would have to be disambiguated from "pipeline not yet run").
    """
    if meeting.status != MeetingStatus.READY:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "MEETING_NOT_READY",
                "message": (
                    f"Meeting is in status {meeting.status.value}, not READY"
                ),
                "details": {"status": meeting.status.value},
            },
        )

    row = await _load_summary(session, meeting.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "SUMMARY_NOT_FOUND",
                "message": (
                    "No summary has been generated yet for this meeting"
                ),
                "details": {"meeting_id": meeting.id},
            },
        )
    return SummaryRead.model_validate(row)


@router.post(
    "/{meeting_id}/summary/regenerate",
    response_model=SummaryRead,
)
async def regenerate_summary(
    meeting: Meeting = Depends(get_meeting_or_404),
) -> SummaryRead:
    """Trigger a fresh summary generation.

    - 409 ``MEETING_NOT_READY`` if the meeting is not ``READY``.
    - 503 ``OLLAMA_UNAVAILABLE`` if Ollama is unreachable at the moment
      of the request (we probe with a short timeout).
    - 200 with the new ``Summary`` row on success.
    """
    _ensure_meeting_ready(meeting)

    # Probe Ollama availability up front so a clear 503 surfaces
    # immediately. The generation task handles JSON-retry logic, but
    # not connection retries.
    ollama = get_llm_client()
    if not await ollama.is_available():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "OLLAMA_UNAVAILABLE",
                "message": "LLM is not reachable. Try again later.",
                "details": {
                    "provider": get_settings().llm_provider,
                    "base_url": ollama.base_url,
                },
            },
        )

    registry = get_registry()

    # Cancel any in-flight summary task for this meeting.
    existing_task = registry.get(meeting.id)
    if existing_task is not None and not existing_task.done():
        existing_task.cancel()
        try:
            await asyncio.wait_for(existing_task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError, Exception):
            pass

    async def _runner() -> Summary | None:
        try:
            return await generate_summary(meeting.id)
        except OllamaUnavailable:
            # Already recorded as a FAILED JobRun inside the service.
            logger.warning(
                "summary.regenerate.ollama_unavailable",
                extra={"meeting_id": meeting.id},
            )
            return None
        finally:
            registry.unregister(meeting.id)

    task = asyncio.create_task(_runner())
    registry.register(meeting.id, task)

    try:
        new_row = await task
    except OllamaUnavailable as exc:  # pragma: no cover - defensive
        # Should not happen — the service re-raises after recording
        # the FAILED JobRun, but ``_runner`` catches and returns None.
        # We translate to 503 for safety.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "OLLAMA_UNAVAILABLE",
                "message": "LLM is not reachable.",
                "details": {"provider": get_settings().llm_provider},
            },
        ) from exc

    if new_row is None:
        # The LLM probe succeeded but the actual call failed (e.g.
        # the connection dropped between probe and generate).
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "OLLAMA_UNAVAILABLE",
                "message": "LLM is not reachable.",
                "details": {"provider": get_settings().llm_provider},
            },
        )

    return SummaryRead.model_validate(new_row)
