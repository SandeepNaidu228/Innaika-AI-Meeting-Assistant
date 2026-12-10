"""FR-16: per-assignee email notifications.

Public surface
--------------
``send_per_assignee_emails(meeting_id, *, session=None) -> list[Notification]``

This is a HOOK. Phase 5 (LLM action-item extraction) will call it after
the extractor populates ``ActionItem`` rows. Phase 2 ships the function
itself plus a unit test that exercises it with a fake emailer.

Behavior
--------
For every ``ActionItem`` of the meeting that has a resolved ``owner_id``:
1. Load the owning ``User``.
2. Build a personalized email (subject "Action item assigned: <task>",
   body includes meeting title, due date, Jira link if any, link back
   to the meeting detail page).
3. Reuse ``app.services.emailer.send_email`` for SMTP delivery with
   the existing disk-fallback path.
4. Write a ``Notification`` row per attempt with status
   ``QUEUED → SENT | FAILED | SKIPPED``.
5. Catch per-recipient SMTP failures so one bad address doesn't stop
   the rest.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session_factory
from app.models import (
    ActionItem,
    JiraLink,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationStatus,
    User,
)
from app.services.emailer import send_email

logger = logging.getLogger("ama.services.notifications")


# Subject prefix per spec FR-16.
_SUBJECT_PREFIX = "Action item assigned: "


def _meeting_url(meeting_id: str, base_url: str = "http://localhost:5173") -> str:
    return f"{base_url.rstrip('/')}/meetings/{meeting_id}"


def _format_due_date(value: Any) -> str:
    """Render an action-item due date as ISO date or empty string."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value)


def _build_action_item_email(
    *,
    user_name: str,
    task: str,
    meeting_title: str,
    meeting_date: str,
    due_date: Any,
    jira_url: str | None,
    view_url: str,
) -> tuple[str, str, str]:
    """Compose the per-assignee email. Returns (subject, body_text, body_html)."""
    subject = f"{_SUBJECT_PREFIX}{task}"
    due_line = _format_due_date(due_date)
    jira_line = f"\nJira ticket: {jira_url}\n" if jira_url else ""

    body_text = (
        f"Hi {user_name},\n\n"
        f"An action item from the meeting \"{meeting_title}\" "
        f"({meeting_date}) has been assigned to you.\n\n"
        f"Task: {task}\n"
        f"Due: {due_line or 'not set'}"
        f"{jira_line}\n"
        f"View meeting: {view_url}\n\n"
        f"-- AI Meeting Assistant\n"
    )
    body_html = (
        f"<html><body>"
        f"<p>Hi {user_name},</p>"
        f"<p>An action item from the meeting <b>{meeting_title}</b> "
        f"({meeting_date}) has been assigned to you.</p>"
        f"<ul>"
        f"<li><b>Task:</b> {task}</li>"
        f"<li><b>Due:</b> {due_line or 'not set'}</li>"
        + (f"<li><b>Jira ticket:</b> <a href=\"{jira_url}\">{jira_url}</a></li>" if jira_url else "")
        + f"</ul>"
        f"<p><a href=\"{view_url}\">View meeting</a></p>"
        f"<p>-- AI Meeting Assistant</p>"
        f"</body></html>"
    )
    return subject, body_text, body_html


async def _resolve_recipients(
    session: AsyncSession, items: Iterable[ActionItem]
) -> dict[str, User]:
    """Return a ``{owner_id: User}`` map for the unique owners in ``items``."""
    owner_ids = {item.owner_id for item in items if item.owner_id}
    if not owner_ids:
        return {}
    rows = (
        await session.execute(select(User).where(User.id.in_(owner_ids)))
    ).scalars().all()
    return {u.id: u for u in rows}


async def _jira_link_for(
    session: AsyncSession, action_item_id: str
) -> JiraLink | None:
    return (
        await session.execute(
            select(JiraLink).where(JiraLink.action_item_id == action_item_id)
        )
    ).scalar_one_or_none()


async def send_per_assignee_emails(
    meeting_id: str,
    *,
    session: AsyncSession | None = None,
) -> list[Notification]:
    """Send one personalized email per owned action item.

    Returns the list of ``Notification`` rows created (one per
    eligible action item). The function never raises for per-recipient
    SMTP failures — each is captured on the corresponding
    ``Notification.error_message`` and the loop continues.

    If no action items have a resolved ``owner_id`` the function
    returns an empty list and records a SKIPPED ``JobRun(NOTIFY)``.
    """
    owns_session = session is None
    if owns_session:
        factory = get_session_factory()
        session = factory()
    assert session is not None

    try:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one_or_none()
        if meeting is None:
            logger.warning(
                "notifications.meeting_not_found",
                extra={"meeting_id": meeting_id},
            )
            return []

        items = (
            await session.execute(
                select(ActionItem).where(ActionItem.meeting_id == meeting_id)
            )
        ).scalars().all()
        eligible = [item for item in items if item.owner_id]
        if not eligible:
            await _record_job(meeting_id, JobStatus.SUCCESS, "No owned action items")
            return []

        users_by_id = await _resolve_recipients(session, eligible)
        view_url = _meeting_url(meeting.id)
        meeting_date = (
            meeting.started_at.isoformat() + "Z"
            if meeting.started_at
            else meeting.created_at.isoformat() + "Z"
        )

        results: list[Notification] = []
        for item in eligible:
            owner = users_by_id.get(item.owner_id) if item.owner_id else None
            if owner is None or not owner.email:
                notification = Notification(
                    id=str(uuid.uuid4()),
                    meeting_id=meeting_id,
                    user_id=item.owner_id,
                    recipient_email=owner.email if owner else "",
                    channel=NotificationChannel.EMAIL,
                    kind=NotificationKind.ACTION_ITEM_ASSIGNED,
                    subject=f"{_SUBJECT_PREFIX}{item.task}",
                    status=NotificationStatus.SKIPPED,
                    error_message="owner has no email address",
                    sent_at=None,
                )
                session.add(notification)
                results.append(notification)
                continue

            jira_link = await _jira_link_for(session, item.id)
            jira_url = jira_link.jira_url if jira_link else None
            subject, body_text, body_html = _build_action_item_email(
                user_name=owner.name,
                task=item.task,
                meeting_title=meeting.title,
                meeting_date=meeting_date,
                due_date=item.due_date,
                jira_url=jira_url,
                view_url=view_url,
            )

            notification = Notification(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                user_id=owner.id,
                recipient_email=owner.email,
                channel=NotificationChannel.EMAIL,
                kind=NotificationKind.ACTION_ITEM_ASSIGNED,
                subject=subject,
                status=NotificationStatus.QUEUED,
                sent_at=None,
            )
            session.add(notification)
            await session.flush()  # ensure the row exists for status updates

            try:
                result = send_email(
                    meeting_id=meeting_id,
                    subject=subject,
                    body_text=body_text,
                    body_html=body_html,
                    recipients=[owner.email],
                )
                if result.get("status") == "sent":
                    notification.status = NotificationStatus.SENT
                else:
                    # Disk-fallback path: treat as SENT (saved) per FR-16
                    # which requires the email be sent or saved.
                    notification.status = NotificationStatus.SENT
                notification.sent_at = datetime.utcnow()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "notifications.send_failed",
                    extra={
                        "meeting_id": meeting_id,
                        "action_item_id": item.id,
                        "user_id": owner.id,
                        "error": str(exc),
                    },
                )
                notification.status = NotificationStatus.FAILED
                notification.error_message = str(exc)[:2000]
            results.append(notification)

        await session.commit()
        await _record_job(meeting_id, JobStatus.SUCCESS, None)
        for n in results:
            await session.refresh(n)
        return results
    except Exception:
        if owns_session:
            await session.rollback()
        raise
    finally:
        if owns_session:
            await session.close()


async def _record_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    """Best-effort audit log. We open our own session so we don't pollute
    the caller's transaction."""
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.NOTIFY,
            status=status,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=error,
        )
        session.add(job)
        try:
            await session.commit()
        except Exception:  # pragma: no cover - audit is best-effort
            await session.rollback()
            logger.exception("notifications.audit_failed", extra={"meeting_id": meeting_id})
