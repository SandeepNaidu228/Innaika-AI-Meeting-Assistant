import logging
import uuid
from collections import defaultdict

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import (
    Meeting,
    Participant,
    SpeakerMapping,
    TranscriptSegment,
)
from app.schemas.segment import (
    SpeakerListEntry,
    SpeakerListResponse,
    SpeakerMapBulkRequest,
    SpeakerMappingRead,
    SpeakerMapRequest,
)

router = APIRouter(prefix="/api/meetings", tags=["speakers"])

_logger = logging.getLogger("ama.routes.speakers")


async def _reembed_meeting_best_effort(meeting_id: str) -> None:
    """Refresh the meeting's search/chat embeddings after a speaker rename.

    Renaming a speaker stamps the new ``speaker_name`` onto transcript
    segments, but AI-Chat answers/citations and semantic-search results
    read speaker names from the chunk metadata captured at embed time.
    Rebuilding the meeting's chunks (the same idempotent re-embed path a
    transcript edit uses — old chunks + vectors are deleted first) makes
    the new names visible in chat and search. Best-effort: a failure is
    logged and never surfaces to the mapping-save response.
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
    except Exception:  # noqa: BLE001 - never break the save over embeddings
        _logger.exception(
            "speakers.reembed_failed", extra={"meeting_id": meeting_id}
        )


@router.get(
    "/{meeting_id}/speakers",
    response_model=SpeakerListResponse,
)
async def list_speakers(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> SpeakerListResponse:
    segs = (
        await session.execute(
            select(TranscriptSegment).where(TranscriptSegment.meeting_id == meeting.id)
        )
    ).scalars().all()
    counts: dict[str, int] = defaultdict(int)
    for s in segs:
        counts[s.speaker_label] += 1

    mappings = (
        await session.execute(
            select(SpeakerMapping).where(SpeakerMapping.meeting_id == meeting.id)
        )
    ).scalars().all()
    map_by_label = {m.speaker_label: m for m in mappings}

    participant_ids = {m.participant_id for m in mappings if m.participant_id}
    participant_name: dict[str, str] = {}
    if participant_ids:
        parts = (
            await session.execute(
                select(Participant).where(Participant.id.in_(participant_ids))
            )
        ).scalars().all()
        participant_name = {p.id: p.name for p in parts}

    items: list[SpeakerListEntry] = []
    for label, count in sorted(counts.items()):
        mapping = map_by_label.get(label)
        items.append(
            SpeakerListEntry(
                speaker_label=label,
                segment_count=count,
                participant_id=mapping.participant_id if mapping else None,
                participant_name=(
                    participant_name.get(mapping.participant_id)
                    if mapping and mapping.participant_id
                    else None
                ),
            )
        )
    # Total number of DISTINCT speakers detected in this meeting — the
    # count of unique diarization labels, not the number of transcript
    # rows (Requirement: speaker count ≠ segment count).
    return SpeakerListResponse(items=items, speaker_count=len(counts))


async def _apply_mapping(
    session: AsyncSession,
    meeting_id: str,
    speaker_label: str,
    participant_id: str | None,
) -> SpeakerMappingRead:
    if participant_id is not None:
        part = (
            await session.execute(
                select(Participant).where(
                    Participant.id == participant_id,
                    Participant.meeting_id == meeting_id,
                )
            )
        ).scalar_one_or_none()
        if part is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "PARTICIPANT_NOT_IN_MEETING",
                    "message": "participant_id does not belong to this meeting",
                    "details": {},
                },
            )

    mapping = (
        await session.execute(
            select(SpeakerMapping).where(
                SpeakerMapping.meeting_id == meeting_id,
                SpeakerMapping.speaker_label == speaker_label,
            )
        )
    ).scalar_one_or_none()
    if mapping is None:
        mapping = SpeakerMapping(
            id=str(uuid.uuid4()),
            meeting_id=meeting_id,
            speaker_label=speaker_label,
            participant_id=participant_id,
        )
        session.add(mapping)
    else:
        mapping.participant_id = participant_id
    await session.commit()
    await session.refresh(mapping)

    if participant_id is not None:
        participant = (
            await session.execute(
                select(Participant).where(Participant.id == participant_id)
            )
        ).scalar_one_or_none()
        speaker_name = participant.name if participant else None
    else:
        speaker_name = None

    segs = (
        await session.execute(
            select(TranscriptSegment).where(
                TranscriptSegment.meeting_id == meeting_id,
                TranscriptSegment.speaker_label == speaker_label,
            )
        )
    ).scalars().all()
    for seg in segs:
        seg.speaker_name = speaker_name
    await session.commit()

    return SpeakerMappingRead.model_validate(mapping)


@router.put(
    "/{meeting_id}/speakers/{speaker_label}",
    response_model=SpeakerMappingRead,
)
async def map_speaker(
    payload: SpeakerMapRequest,
    background_tasks: BackgroundTasks,
    meeting_id: str,
    speaker_label: str,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> SpeakerMappingRead:
    result = await _apply_mapping(
        session, meeting.id, speaker_label, payload.participant_id
    )
    # Propagate the rename into chat/search embeddings (best-effort).
    if payload.participant_id is not None:
        background_tasks.add_task(_reembed_meeting_best_effort, meeting.id)
    return result


@router.put(
    "/{meeting_id}/speakers",
    response_model=list[SpeakerMappingRead],
)
async def bulk_map_speakers(
    payload: SpeakerMapBulkRequest,
    background_tasks: BackgroundTasks,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> list[SpeakerMappingRead]:
    out: list[SpeakerMappingRead] = []
    for label, participant_id in payload.mapping.items():
        out.append(
            await _apply_mapping(session, meeting.id, label, participant_id)
        )
    # Propagate renames into chat/search embeddings once per save
    # (best-effort background task; skipped when nothing was assigned).
    if any(participant_id is not None for participant_id in payload.mapping.values()):
        background_tasks.add_task(_reembed_meeting_best_effort, meeting.id)
    return out
