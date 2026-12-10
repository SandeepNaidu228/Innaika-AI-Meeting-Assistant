"""Notifications — read-only HTTP surface.

Notifications are created by the service layer (see
``app.services.notifications.send_per_assignee_emails``). External
clients can only list and read them.

Endpoints
---------
- GET /api/notifications?meeting_id=&user_id=&limit=&offset=   → list
- GET /api/notifications/{id}                                   → 200 / 404
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import Notification
from app.schemas.notification import NotificationListResponse, NotificationRead

logger = logging.getLogger("ama.routes.notifications")

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("", response_model=NotificationListResponse)
async def list_notifications(
    meeting_id: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db),
) -> NotificationListResponse:
    """List notifications, optionally filtered by meeting or user."""
    stmt = select(Notification).order_by(Notification.created_at.desc())
    count_stmt = select(func.count(Notification.id))
    if meeting_id is not None:
        stmt = stmt.where(Notification.meeting_id == meeting_id)
        count_stmt = count_stmt.where(Notification.meeting_id == meeting_id)
    if user_id is not None:
        stmt = stmt.where(Notification.user_id == user_id)
        count_stmt = count_stmt.where(Notification.user_id == user_id)
    total = (await session.execute(count_stmt)).scalar_one()
    rows = (
        await session.execute(stmt.limit(limit).offset(offset))
    ).scalars().all()
    return NotificationListResponse(
        items=[NotificationRead.model_validate(n) for n in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{notification_id}", response_model=NotificationRead)
async def get_notification(
    notification_id: str,
    session: AsyncSession = Depends(get_db),
) -> NotificationRead:
    notification = (
        await session.execute(
            select(Notification).where(Notification.id == notification_id)
        )
    ).scalar_one_or_none()
    if notification is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "NOTIFICATION_NOT_FOUND",
                "message": f"Notification {notification_id} not found",
                "details": {},
            },
        )
    return NotificationRead.model_validate(notification)
