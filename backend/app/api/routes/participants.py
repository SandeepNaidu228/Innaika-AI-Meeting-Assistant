import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import Meeting, Participant
from app.schemas.participant import ParticipantCreate, ParticipantRead

router = APIRouter(prefix="/api/meetings", tags=["participants"])


@router.get(
    "/{meeting_id}/participants",
    response_model=list[ParticipantRead],
)
async def list_participants(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> list[ParticipantRead]:
    rows = (
        await session.execute(
            select(Participant).where(Participant.meeting_id == meeting.id)
        )
    ).scalars().all()
    return [ParticipantRead.model_validate(p) for p in rows]


@router.post(
    "/{meeting_id}/participants",
    response_model=ParticipantRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_participant(
    payload: ParticipantCreate,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> ParticipantRead:
    participant = Participant(
        id=str(uuid.uuid4()),
        meeting_id=meeting.id,
        name=payload.name.strip(),
        email=payload.email,
        role=payload.role,
        participant_id=payload.participant_id,
        participant_link=payload.participant_link,
    )
    session.add(participant)
    await session.commit()
    await session.refresh(participant)
    return ParticipantRead.model_validate(participant)


@router.delete(
    "/{meeting_id}/participants/{participant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_participant(
    meeting_id: str,
    participant_id: str,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> None:
    participant = (
        await session.execute(
            select(Participant).where(
                Participant.id == participant_id,
                Participant.meeting_id == meeting.id,
            )
        )
    ).scalar_one_or_none()
    if participant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "PARTICIPANT_NOT_FOUND",
                "message": f"Participant {participant_id} not found",
                "details": {},
            },
        )
    await session.delete(participant)
    await session.commit()
    return None
