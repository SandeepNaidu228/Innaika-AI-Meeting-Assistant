
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import JobRun, Meeting
from app.schemas.job import JobRunRead

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.get("/{meeting_id}", response_model=list[JobRunRead])
async def list_jobs(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> list[JobRunRead]:
    rows = (
        await session.execute(
            select(JobRun)
            .where(JobRun.meeting_id == meeting.id)
            .order_by(JobRun.started_at.asc().nulls_last())
        )
    ).scalars().all()
    return [JobRunRead.model_validate(j) for j in rows]
