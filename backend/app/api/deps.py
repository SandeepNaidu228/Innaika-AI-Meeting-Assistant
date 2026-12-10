from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import Meeting, MeetingStatus


async def get_meeting_or_404(
    meeting_id: str,
    session: AsyncSession = Depends(get_db),
) -> Meeting:
    meeting = (
        await session.execute(select(Meeting).where(Meeting.id == meeting_id))
    ).scalar_one_or_none()
    if meeting is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "MEETING_NOT_FOUND",
                "message": f"Meeting {meeting_id} not found",
                "details": {},
            },
        )
    return meeting


def ensure_meeting_ready(meeting: Meeting) -> None:
    if meeting.status != MeetingStatus.READY:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MEETING_NOT_READY",
                "message": f"Meeting is in status {meeting.status.value}, not READY",
                "details": {"status": meeting.status.value},
            },
        )