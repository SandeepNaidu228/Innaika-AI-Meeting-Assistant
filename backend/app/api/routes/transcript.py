
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import Meeting, MeetingStatus, TranscriptSegment
from app.schemas.segment import SegmentRead, SegmentUpdate

router = APIRouter(prefix="/api/meetings", tags=["transcript"])


@router.get(
    "/{meeting_id}/transcript",
    response_model=list[SegmentRead],
)
async def get_transcript(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> list[SegmentRead]:
    segs = (
        await session.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id == meeting.id)
            .order_by(TranscriptSegment.start_time)
        )
    ).scalars().all()
    return [SegmentRead.model_validate(s) for s in segs]


@router.patch(
    "/{meeting_id}/segments/{segment_id}",
    response_model=SegmentRead,
)
async def update_segment(
    payload: SegmentUpdate,
    meeting_id: str,
    segment_id: str,
    background_tasks: BackgroundTasks,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> SegmentRead:
    if meeting.status != MeetingStatus.READY:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MEETING_NOT_READY",
                "message": "Transcript can only be edited when meeting is READY",
                "details": {"status": meeting.status.value},
            },
        )
    seg = (
        await session.execute(
            select(TranscriptSegment).where(
                TranscriptSegment.id == segment_id,
                TranscriptSegment.meeting_id == meeting.id,
            )
        )
    ).scalar_one_or_none()
    if seg is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "SEGMENT_NOT_FOUND",
                "message": f"Segment {segment_id} not found",
                "details": {},
            },
        )
    if payload.text is not None:
        seg.text = payload.text
    if payload.speaker_label is not None:
        seg.speaker_label = payload.speaker_label
    await session.commit()
    await session.refresh(seg)

    # Phase 7 (FR-21): a transcript edit invalidates the meeting's
    # existing ``EmbeddingChunk`` rows + ChromaDB vectors. Enqueue
    # the embeddings hook as a background task so the PATCH response
    # stays snappy. The hook deletes the old chunks + vectors and
    # rebuilds them from the new transcript + summary.
    background_tasks.add_task(
        _enqueue_reembed_after_transcript_edit, meeting.id
    )

    return SegmentRead.model_validate(seg)


async def _enqueue_reembed_after_transcript_edit(meeting_id: str) -> None:
    """Background task: re-embed a meeting after a transcript edit.

    We use the pipeline helper for consistency with the post-summary
    hook. Failures are logged + swallowed (the meeting stays READY
    and search/chat degrade to the ILIKE fallback).
    """
    from app.config import get_settings
    from app.services.embeddings import EmbeddingUnavailable, embed_meeting

    settings = get_settings()
    if not settings.enable_embeddings_pipeline:
        return
    try:
        await embed_meeting(meeting_id)
    except EmbeddingUnavailable:
        # Already recorded as a FAILED JobRun inside the service.
        return
    except Exception:  # noqa: BLE001
        # Best-effort: log and let the meeting stay READY.
        import logging

        logging.getLogger("ama.routes.transcript").exception(
            "transcript.reembed_failed", extra={"meeting_id": meeting_id}
        )
