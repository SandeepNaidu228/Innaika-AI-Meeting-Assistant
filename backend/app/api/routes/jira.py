"""FR-10: Jira push HTTP surface (Phase 6, promoted from DEFERRED).

Endpoints
---------
- ``POST /api/meetings/{id}/jira/push``
    Body: ``{action_item_ids?: string[]}`` (defaults to all ``OPEN``
    items with no successful ``JiraLink``). For each item, the
    endpoint calls :func:`app.services.jira.create_issue` and writes
    a ``JiraLink`` row. The response is::

        {
          "created": [{action_item_id, jira_key, jira_url}],
          "skipped": [{action_item_id, jira_key, jira_url}],
          "failed":  [{action_item_id, error}]
        }

    Per-item try/except isolates failures: one failed Jira call
    records ``error_message`` on the ``JiraLink`` row and the loop
    continues with the rest. Never crashes the whole batch.

    Returns 503 ``JIRA_NOT_CONFIGURED`` if the env vars are missing.

- ``GET /api/meetings/{id}/jira/links``
    Returns the list of ``JiraLink`` rows for the meeting. 404 if
    the meeting is missing. Used by the frontend to display the
    per-meeting list of created Jira tickets.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import (
    ActionItem,
    ActionItemStatus,
    JiraLink,
    Meeting,
)
from app.schemas.jira import JiraLinkRead
from app.services.jira import (
    JiraAPIError,
    JiraClient,
)
from app.services.jira import (
    is_configured as jira_is_configured,
)

logger = logging.getLogger("ama.routes.jira")

router = APIRouter(prefix="/api/meetings", tags=["jira"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class JiraPushRequest(BaseModel):
    """Body of ``POST /api/meetings/{id}/jira/push``."""

    action_item_ids: list[str] | None = None


class JiraPushCreatedItem(BaseModel):
    action_item_id: str
    jira_key: str
    jira_url: str


class JiraPushSkippedItem(BaseModel):
    action_item_id: str
    jira_key: str
    jira_url: str


class JiraPushFailedItem(BaseModel):
    action_item_id: str
    error: str


class JiraPushResponse(BaseModel):
    created: list[JiraPushCreatedItem] = []
    skipped: list[JiraPushSkippedItem] = []
    failed: list[JiraPushFailedItem] = []


class JiraLinkListResponse(BaseModel):
    items: list[JiraLinkRead] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _jira_url_for(base_url: str, jira_key: str) -> str:
    return f"{base_url.rstrip('/')}/browse/{jira_key}"


def _jira_not_configured_503() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "JIRA_NOT_CONFIGURED",
            "message": (
                "Jira integration is not configured. Set JIRA_BASE_URL, "
                "JIRA_USER_EMAIL, and JIRA_API_TOKEN in the backend .env."
            ),
            "details": {},
        },
    )


def _select_push_targets(
    meeting_id: str,
    items: list[ActionItem],
    requested_ids: list[str] | None,
) -> list[ActionItem]:
    """Return the list of action items to push, in stable order.

    If ``requested_ids`` is non-empty, filter to those ids (ignoring
    ids that don't belong to this meeting — they would be a 4xx from
    the client but we silently drop them to keep the push "best
    effort"). If ``requested_ids`` is None or empty, return all
    ``OPEN`` items (the default behavior).
    """
    if requested_ids:
        ids_set = set(requested_ids)
        return [item for item in items if item.id in ids_set]
    return [item for item in items if item.status == ActionItemStatus.OPEN]


# ---------------------------------------------------------------------------
# POST push
# ---------------------------------------------------------------------------


@router.post(
    "/{meeting_id}/jira/push",
    response_model=JiraPushResponse,
)
async def push_to_jira(
    meeting_id: str,
    payload: JiraPushRequest | None = None,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> JiraPushResponse:
    """Push the meeting's ``OPEN`` action items to Jira (FR-10).

    Behavior summary
    ----------------
    1. If the Jira credentials are missing, return 503
       ``JIRA_NOT_CONFIGURED``.
    2. Load the meeting's action items.
    3. Determine the target set:
       - If ``action_item_ids`` is non-empty, push only those.
       - Otherwise, push all ``OPEN`` items that do not already have
         a successful ``JiraLink`` (i.e. no row, or a row with
         ``error_message`` set).
    4. For each target, try ``create_issue(item)``:
       - Success → create/update a ``JiraLink`` row, append to
         ``created``.
       - Existing successful ``JiraLink`` → append to ``skipped``.
       - ``JiraAPIError`` → create a ``JiraLink`` row with empty
         ``jira_key`` / ``jira_url`` and ``error_message`` set,
         append to ``failed``.
    5. Return 200 with the three lists.

    Per-item try/except isolates failures (per spec §11.6 AC #27).
    """
    if not jira_is_configured():
        raise _jira_not_configured_503()

    requested_ids = payload.action_item_ids if payload else None

    # Load all of the meeting's action items in a single query.
    rows = (
        await session.execute(
            select(ActionItem).where(ActionItem.meeting_id == meeting_id)
        )
    ).scalars().all()

    targets = _select_push_targets(meeting_id, list(rows), requested_ids)
    if not targets:
        return JiraPushResponse()

    # Load existing JiraLink rows for the targets so we can decide
    # which items are already pushed (skipped) vs. which need a fresh
    # call.
    target_ids = [item.id for item in targets]
    existing_links = (
        await session.execute(
            select(JiraLink).where(JiraLink.action_item_id.in_(target_ids))
        )
    ).scalars().all()
    existing_by_item: dict[str, JiraLink] = {link.action_item_id: link for link in existing_links}

    client = JiraClient()
    created: list[JiraPushCreatedItem] = []
    skipped: list[JiraPushSkippedItem] = []
    failed: list[JiraPushFailedItem] = []

    for item in targets:
        existing = existing_by_item.get(item.id)
        if existing is not None and not existing.error_message and existing.jira_key:
            # Already pushed successfully — skip (per spec).
            skipped.append(
                JiraPushSkippedItem(
                    action_item_id=item.id,
                    jira_key=existing.jira_key,
                    jira_url=existing.jira_url,
                )
            )
            continue

        try:
            jira_key, jira_url = await client.create_issue(item)
        except JiraAPIError as exc:
            logger.warning(
                "jira.create_issue_failed",
                extra={
                    "meeting_id": meeting_id,
                    "action_item_id": item.id,
                    "status_code": exc.status_code,
                    "error": exc.response_text,
                },
            )
            error_text = (
                f"Jira API error {exc.status_code}: {exc.response_text[:200]}"
            )
            # Record the failure on a JiraLink row so the user can see
            # which items failed and why. The spec mandates
            # "records error_message on the JiraLink row" (AC #27).
            if existing is not None:
                existing.error_message = error_text
                existing.jira_key = ""
                existing.jira_url = ""
                await session.flush()
            else:
                link = JiraLink(
                    id=str(uuid.uuid4()),
                    action_item_id=item.id,
                    meeting_id=meeting_id,
                    jira_key="",
                    jira_url="",
                    created_at=datetime.utcnow(),
                    error_message=error_text,
                )
                session.add(link)
            failed.append(
                JiraPushFailedItem(
                    action_item_id=item.id, error=error_text
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001
            # Network / unexpected errors — same per-item isolation.
            logger.exception(
                "jira.create_issue_unexpected_error",
                extra={
                    "meeting_id": meeting_id,
                    "action_item_id": item.id,
                    "error": str(exc),
                },
            )
            error_text = f"Unexpected error: {exc.__class__.__name__}: {exc}"[:2000]
            if existing is not None:
                existing.error_message = error_text
                existing.jira_key = ""
                existing.jira_url = ""
                await session.flush()
            else:
                link = JiraLink(
                    id=str(uuid.uuid4()),
                    action_item_id=item.id,
                    meeting_id=meeting_id,
                    jira_key="",
                    jira_url="",
                    created_at=datetime.utcnow(),
                    error_message=error_text,
                )
                session.add(link)
            failed.append(
                JiraPushFailedItem(
                    action_item_id=item.id, error=error_text
                )
            )
            continue

        # Success — write/update the JiraLink row.
        if existing is not None:
            existing.jira_key = jira_key
            existing.jira_url = jira_url
            existing.error_message = None
            existing.created_at = datetime.utcnow()
            await session.flush()
        else:
            link = JiraLink(
                id=str(uuid.uuid4()),
                action_item_id=item.id,
                meeting_id=meeting_id,
                jira_key=jira_key,
                jira_url=jira_url,
                created_at=datetime.utcnow(),
                error_message=None,
            )
            session.add(link)
        created.append(
            JiraPushCreatedItem(
                action_item_id=item.id,
                jira_key=jira_key,
                jira_url=jira_url,
            )
        )

    await session.commit()

    return JiraPushResponse(
        created=created, skipped=skipped, failed=failed
    )


# ---------------------------------------------------------------------------
# GET links
# ---------------------------------------------------------------------------


@router.get(
    "/{meeting_id}/jira/links",
    response_model=JiraLinkListResponse,
)
async def list_jira_links(
    meeting_id: str,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> JiraLinkListResponse:
    """List the ``JiraLink`` rows for the meeting.

    200 with ``{items: [...]}``. 404 ``MEETING_NOT_FOUND`` for an
    unknown id (handled by ``get_meeting_or_404``). The list is
    ordered by ``created_at`` ascending so the UI sees a stable
    sequence.
    """
    rows = (
        await session.execute(
            select(JiraLink)
            .where(JiraLink.meeting_id == meeting_id)
            .order_by(JiraLink.created_at.asc())
        )
    ).scalars().all()
    # The unused ``meeting`` parameter is kept for the 404 dep; assert
    # so the linter doesn't complain (and the parameter is genuinely
    # used to trigger the 404).
    _ = meeting  # noqa: F841
    return JiraLinkListResponse(
        items=[JiraLinkRead.model_validate(r) for r in rows]
    )
