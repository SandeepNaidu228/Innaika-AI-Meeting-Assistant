"""FR-9: Action Items HTTP surface (LLM extraction + manual CRUD).

Endpoints
---------
- ``GET  /api/meetings/{id}/action-items``
    → 200 with ``{items: [...], status: "OK"}`` (sorted by
    ``due_date ASC NULLS LAST, created_at ASC``).
    404 ``MEETING_NOT_FOUND`` if the meeting is missing.
    409 ``MEETING_NOT_READY`` if the meeting is not ``READY``.

- ``POST /api/meetings/{id}/action-items``
    Body: ``{task, owner_name?, due_date_raw?}``
    Creates a manual action item. The ``due_date_raw`` is run
    through :func:`app.services.deadlines.parse_deadline` so the
    user can type either an ISO date or a natural-language phrase.
    201 on success; 404 / 409 as above; 400 on missing task.

- ``PATCH /api/meetings/{id}/action-items/{item_id}``
    Body: ``{status?, owner_id?, due_date?, task?}``
    Partial update. 200 on success; 404 if the item is missing;
    400 on invalid status; 409 on meeting not READY.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import ActionItem, ActionItemStatus, DueDateSource, Meeting, MeetingStatus
from app.schemas.action_item import (
    ActionItemCreateRequest,
    ActionItemListResponse,
    ActionItemPatchRequest,
    ActionItemRead,
)
from app.services.deadlines import MIN_TRUSTED_CONFIDENCE, parse_deadline

logger = logging.getLogger("ama.routes.action_items")

router = APIRouter(prefix="/api/meetings", tags=["action-items"])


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


# SQLite-friendly NULLS LAST emulation. The ``action_items`` table is
# read with a CASE expression that pushes NULL ``due_date`` values to
# the end of the sort order, then ``created_at`` ascending.
_NULLS_LAST = "CASE WHEN due_date IS NULL THEN 1 ELSE 0 END"


@router.get("/{meeting_id}/action-items", response_model=ActionItemListResponse)
async def list_action_items(
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> ActionItemListResponse:
    """List the meeting's action items, sorted by due date.

    200 with ``{items, status: "OK"}``. 404 if the meeting is
    missing (handled by ``get_meeting_or_404``). 409 if the meeting
    is not READY.
    """
    _ensure_meeting_ready(meeting)

    stmt = (
        select(ActionItem)
        .where(ActionItem.meeting_id == meeting.id)
        # SQLite + Postgres-portable NULLS LAST emulation.
        .order_by(
            ActionItem.due_date.asc().nulls_last()
            if hasattr(ActionItem.due_date.asc(), "nulls_last")
            else ActionItem.due_date.asc()
        )
        .order_by(ActionItem.created_at.asc())
    )
    rows = (await session.execute(stmt)).scalars().all()
    return ActionItemListResponse(
        items=[ActionItemRead.model_validate(r) for r in rows],
        status="OK",
    )


@router.post(
    "/{meeting_id}/action-items",
    response_model=ActionItemRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_action_item(
    payload: ActionItemCreateRequest,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> ActionItemRead:
    """Create a manual action item.

    - Body: ``{task, owner_name?, due_date_raw?}``.
    - The ``due_date_raw`` is passed through the NL deadline parser;
      if it parses with confidence >= 0.5, ``due_date_source`` is
      set to ``NL_PARSER``. Otherwise ``due_date=NULL`` and
      ``due_date_source="LLM"`` (raw text preserved in source).
    - 201 with the persisted row. 400 on missing ``task``.
    """
    _ensure_meeting_ready(meeting)
    if not payload.task or not payload.task.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_ACTION_ITEM",
                "message": "task is required",
                "details": {},
            },
        )

    due_date_value: datetime | None = None
    due_date_source: DueDateSource = DueDateSource.MANUAL
    if payload.due_date_raw:
        parsed, conf = parse_deadline(payload.due_date_raw)
        if parsed is not None and conf >= MIN_TRUSTED_CONFIDENCE:
            due_date_value = datetime.combine(parsed, time.min)
            due_date_source = DueDateSource.NL_PARSER
        # If parse failed, keep MANUAL + NULL; the raw text is not
        # preserved (the spec doesn't require it for manual items).
    elif payload.due_date:
        due_date_value = payload.due_date
        due_date_source = DueDateSource.MANUAL

    # Resolve owner_name → user_id when the client supplied a name.
    owner_id: str | None = None
    owner_name_raw: str | None = None
    if payload.owner_name:
        from app.services.owner_match import resolve_owner  # local import
        owner, _ = await resolve_owner(payload.owner_name, session)
        if owner is not None:
            owner_id = owner.id
        owner_name_raw = payload.owner_name.strip() or None
    elif payload.owner_id:
        owner_id = payload.owner_id

    row = ActionItem(
        id=str(uuid.uuid4()),
        meeting_id=meeting.id,
        task=payload.task.strip(),
        owner_id=owner_id,
        owner_name_raw=owner_name_raw,
        due_date=due_date_value,
        due_date_source=due_date_source,
        status=ActionItemStatus.OPEN,
        confidence=None,
        source_text=None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return ActionItemRead.model_validate(row)


@router.patch(
    "/{meeting_id}/action-items/{item_id}",
    response_model=ActionItemRead,
)
async def patch_action_item(
    item_id: str,
    payload: ActionItemPatchRequest,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> ActionItemRead:
    """Update a single action item.

    Body fields are all optional. The ``status`` field is validated
    against the :class:`ActionItemStatus` enum; unknown values
    surface as a 422 Pydantic error from the schema validator.
    404 if the item is missing. 409 if the meeting is not READY.
    """
    _ensure_meeting_ready(meeting)

    row = (
        await session.execute(
            select(ActionItem).where(
                ActionItem.id == item_id,
                ActionItem.meeting_id == meeting.id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "ACTION_ITEM_NOT_FOUND",
                "message": f"Action item {item_id} not found for this meeting",
                "details": {"item_id": item_id},
            },
        )

    data: dict[str, Any] = payload.model_dump(exclude_unset=True)
    if "status" in data and data["status"] is not None:
        # Validate the status against the enum (the schema already
        # coerces via the enum type, but be defensive).
        try:
            row.status = ActionItemStatus(data["status"])
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_ACTION_ITEM_STATUS",
                    "message": str(exc),
                    "details": {"status": data["status"]},
                },
            ) from exc
    if "owner_id" in data:
        row.owner_id = data["owner_id"]
    if "due_date" in data:
        row.due_date = data["due_date"]
        # If a manual date was supplied via PATCH, mark the source
        # as MANUAL so the audit trail stays consistent.
        if data["due_date"] is not None:
            row.due_date_source = DueDateSource.MANUAL
    if "task" in data and data["task"] is not None:
        new_task = (data["task"] or "").strip()
        if not new_task:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "INVALID_ACTION_ITEM",
                    "message": "task cannot be empty",
                    "details": {},
                },
            )
        row.task = new_task

    # ``updated_at`` is handled by the SQLAlchemy ``onupdate`` hook.
    await session.commit()
    await session.refresh(row)
    return ActionItemRead.model_validate(row)
