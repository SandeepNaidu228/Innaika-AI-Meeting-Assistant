"""Automatic full-meeting summary email (pipeline hook).

The pipeline calls :func:`send_meeting_summary_email` once the meeting
is ``READY`` and the LLM hooks (summary + action items + Jira) have
finished. It composes one email per meeting containing:

- meeting title / date / duration / language
- the AI summary (executive summary + key points + decisions + risks
  + next steps)
- the extracted action items
- Jira ticket links (when available)
- the full transcript (truncated to a safe size)
- the participant list

Delivery uses :func:`app.services.emailer.send_email` (SMTP with the
existing disk-fallback path), so the feature works out of the box even
when no SMTP server is configured.

Idempotency
-----------
The hook is idempotent: it records a ``JobRun(EMAIL, SUCCESS)`` on
success and skips the send when one already exists for the meeting
(e.g. when a user re-processes a meeting). A FAILED ``JobRun`` is
recorded when delivery fails, so the auto-finalize retry loop never
re-triggers the send.

Failure isolation
-----------------
Like the per-assignee emails (FR-16), SMTP failures are isolated per
recipient: one bad address cannot block the rest. If no recipient is
available the hook records a SKIPPED ``JobRun(EMAIL)`` and returns.

When the meeting has no generated summary yet, the hook records a
FAILED ``JobRun(EMAIL)`` ("summary not generated yet") and skips the
send instead of emailing a misleading "No meeting summary
available." digest. Because FAILED does not count as "already sent",
the auto-finalize scheduler re-attempts the email once the summary
exists.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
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
    Participant,
    Summary,
    TranscriptSegment,
)
from app.services.emailer import (
    render_action_items_table,
    render_meeting_email,
    send_email,
)

logger = logging.getLogger("ama.services.meeting_email")

# Cap for the transcript excerpt embedded in the email.
_MAX_TRANSCRIPT_CHARS = 25_000


def _summary_has_content(summary: Summary | None) -> bool:
    """True iff the Summary row carries any actual summary content.

    A row persisted by the malformed-output fallback in
    :func:`app.services.summarize.generate_summary` has every field
    empty; emailing it would still read "No meeting summary
    available." so it is treated as "no summary".
    """
    if summary is None:
        return False
    if summary.executive_summary:
        return True
    for raw in (
        summary.key_points,
        summary.decisions,
        summary.risks,
        summary.next_steps,
    ):
        if not raw:
            continue
        try:
            items = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            items = raw.strip()
        if items:
            return True
    return False


def _decode_list_field(value: str | None) -> list[str]:
    """Decode a JSON-encoded list field stored on the Summary row."""
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def _summary_data(summary: Summary | None) -> dict[str, Any]:
    """Structured summary for the rich HTML email cards."""
    if summary is None:
        return {}
    return {
        "executive_summary": summary.executive_summary or "",
        "key_points": _decode_list_field(summary.key_points),
        "decisions": _decode_list_field(summary.decisions),
        "risks": _decode_list_field(summary.risks),
        "next_steps": _decode_list_field(summary.next_steps),
    }


def _summary_sections(summary: Summary | None) -> str:
    """Render the Summary row into the plain-text section of the email."""
    if summary is None:
        return "No meeting summary available."
    parts: list[str] = []
    if summary.executive_summary:
        parts.append(summary.executive_summary)
    if summary.key_points:
        parts.append(f"\nKey Points:\n{summary.key_points}")
    if summary.decisions:
        parts.append(f"\nDecisions:\n{summary.decisions}")
    if summary.risks:
        parts.append(f"\nRisks:\n{summary.risks}")
    if summary.next_steps:
        parts.append(f"\nNext Steps:\n{summary.next_steps}")
    return "\n".join(parts) if parts else "No meeting summary available."


def _action_items_sections(items: list[ActionItem]) -> str:
    """Render the meeting's action items into the email section."""
    if not items:
        return "No action items available."
    parts: list[str] = []
    for idx, item in enumerate(items, 1):
        owner = item.owner_name_raw or "Unassigned"
        due = item.due_date.date().isoformat() if item.due_date else "No due date"
        parts.append(
            f"{idx}. {item.task}\n"
            f"   Owner: {owner}\n"
            f"   Due: {due}\n"
            f"   Status: {item.status.value}"
        )
    return "\n\n".join(parts)


def _jira_lines(links: list[JiraLink]) -> str:
    """Render Jira links (``KEY — URL``) for the email, if any."""
    rows = [link for link in links if link.jira_key]
    if not rows:
        return ""
    return "\n".join(f"{link.jira_key}: {link.jira_url}" for link in rows)


def _participant_lines(participants: list[Participant]) -> str:
    if not participants:
        return ""
    return "\n".join(
        f"- {p.name}" + (f" <{p.email}>" if p.email else "")
        for p in participants
    )


async def _recipients_for(
    session: AsyncSession, meeting: Meeting
) -> list[str]:
    """Resolve the email recipients for the meeting.

    Precedence: ``EMAIL_AUTO_RECIPIENTS`` (comma-separated override)
    → participants with an email address.
    """
    settings = get_settings()
    override = [
        r.strip()
        for r in settings.email_auto_recipients.split(",")
        if r.strip()
    ]
    if override:
        return override
    parts = (
        await session.execute(
            select(Participant).where(
                Participant.meeting_id == meeting.id,
                Participant.email.is_not(None),
            )
        )
    ).scalars().all()
    return [p.email for p in parts if p.email]


async def _already_sent(meeting_id: str) -> bool:
    """True iff a previous automatic send already SUCCEEDED."""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(JobRun.id)
                .where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMAIL,
                    JobRun.status == JobStatus.SUCCESS,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return row is not None


async def _record_email_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.EMAIL,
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
            logger.exception(
                "meeting_email.audit_failed", extra={"meeting_id": meeting_id}
            )


async def _record_notification(
    *,
    meeting_id: str,
    recipient_email: str,
    subject: str,
    status: NotificationStatus,
    error: str | None,
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Notification(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                user_id=None,
                recipient_email=recipient_email,
                channel=NotificationChannel.EMAIL,
                kind=NotificationKind.SUMMARY,
                subject=subject,
                status=status,
                error_message=error,
                sent_at=datetime.utcnow() if status == NotificationStatus.SENT else None,
            )
        )
        try:
            await session.commit()
        except Exception:  # pragma: no cover - audit is best-effort
            await session.rollback()
            logger.exception(
                "meeting_email.notification_audit_failed",
                extra={"meeting_id": meeting_id},
            )


async def send_meeting_summary_email(
    meeting_id: str,
    *,
    session: AsyncSession | None = None,  # noqa: ARG001 - reserved
) -> dict[str, Any]:
    """Send (or persist) the automatic meeting summary email.

    Returns a dict with ``status`` in
    ``{"sent", "saved", "skipped"}`` plus ``recipients`` and a human
    readable ``message``. Never raises: delivery and audit failures
    are logged and returned in the dict.
    """
    if await _already_sent(meeting_id):
        logger.info(
            "meeting_email.already_sent", extra={"meeting_id": meeting_id}
        )
        return {"status": "skipped", "recipients": [], "message": "Already sent"}

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one_or_none()
        if meeting is None:
            return {"status": "skipped", "recipients": [], "message": "Meeting not found"}

        recipients = await _recipients_for(session, meeting)
        if not recipients:
            # Recorded as FAILED (not SUCCESS) so a later reprocess (or a
            # participant being added) re-attempts the send — recording
            # SUCCESS here would permanently mark the meeting "already
            # sent" even though nothing was delivered.
            await _record_email_job(
                meeting_id,
                JobStatus.FAILED,
                "SKIPPED: no recipients (set EMAIL_AUTO_RECIPIENTS or add participant emails)",
            )
            logger.info(
                "meeting_email.no_recipients", extra={"meeting_id": meeting_id}
            )
            return {"status": "skipped", "recipients": [], "message": "No recipients"}

        summary = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalar_one_or_none()

        if not _summary_has_content(summary):
            # Never send a misleading "No meeting summary available."
            # digest. Record FAILED (not SUCCESS) so the send stays
            # eligible: the auto-finalize scheduler re-attempts the
            # email once the summary has actually been generated.
            await _record_email_job(
                meeting_id,
                JobStatus.FAILED,
                "SKIPPED: summary not generated yet; will re-send once it exists",
            )
            logger.info(
                "meeting_email.no_summary", extra={"meeting_id": meeting_id}
            )
            return {
                "status": "skipped",
                "recipients": [],
                "message": "Summary not generated yet",
            }

        items = (
            await session.execute(
                select(ActionItem)
                .where(ActionItem.meeting_id == meeting_id)
                .order_by(ActionItem.created_at)
            )
        ).scalars().all()
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
        segs = (
            await session.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .order_by(TranscriptSegment.start_time)
            )
        ).scalars().all()
        participants = (
            await session.execute(
                select(Participant)
                .where(Participant.meeting_id == meeting_id)
                .order_by(Participant.name)
            )
        ).scalars().all()

    transcript_text = "\n".join(f"[{s.speaker_label}] {s.text}" for s in segs)
    if len(transcript_text) > _MAX_TRANSCRIPT_CHARS:
        transcript_text = (
            transcript_text[:_MAX_TRANSCRIPT_CHARS] + "\n... (truncated)"
        )

    summary_text = _summary_sections(summary)
    action_items_text = _action_items_sections(list(items))
    jira_text = _jira_lines(list(links))
    participant_text = _participant_lines(list(participants))

    # Append the Jira + participant sections to the action-items block
    # so the plain-text email carries everything the spec requires.
    extra: list[str] = []
    if jira_text:
        extra.append(f"Jira Tickets:\n{jira_text}")
    if participant_text:
        extra.append(f"Participants:\n{participant_text}")
    if extra:
        action_items_text = (
            f"{action_items_text}\n\n" + "\n\n".join(extra)
        ).strip()

    # The HTML body renders the action items as a real table (the plain
    # text alternative keeps the text format for the spec + tests). The
    # Jira links are embedded as clickable cells; the participant list
    # (previously part of the action-items text block) is kept in the
    # HTML body as a compact table so HTML recipients don't lose it.
    jira_by_item: dict[str, dict[str, str]] = {}
    for link in links:
        if link.jira_key:
            jira_by_item[link.action_item_id] = {
                "key": link.jira_key,
                "url": link.jira_url or "",
            }
    action_items_data = [
        {
            "task": item.task,
            "owner": item.owner_name_raw or "Unassigned",
            "due": (
                item.due_date.date().isoformat()
                if item.due_date
                else "No due date"
            ),
            "status": item.status.value,
            "jira": jira_by_item.get(item.id),
        }
        for item in items
    ]
    action_items_html = render_action_items_table(action_items_data)

    # Structured data for the rich HTML rendering (summary cards,
    # badge-styled action items, speaker-labelled transcript rows and
    # participant avatars). The plain-text fields above are still
    # passed through for the text version and as fallbacks.
    transcript_segments = [
        {
            "speaker_label": s.speaker_label,
            "text": s.text,
            "start_time": s.start_time,
            "end_time": s.end_time,
        }
        for s in segs
    ]
    participants_data = [
        {"name": p.name, "email": p.email} for p in participants
    ]

    view_url = f"http://localhost:5173/meetings/{meeting_id}"
    body_text, body_html = render_meeting_email(
        title=meeting.title,
        created_at=meeting.created_at.isoformat() + "Z",
        duration=meeting.duration_seconds,
        language=meeting.language,
        transcript_excerpt=transcript_text or "(no transcript yet)",
        view_url=view_url,
        summary_text=summary_text,
        action_items_text=action_items_text,
        action_items_html=action_items_html,
        summary=_summary_data(summary),
        action_items=action_items_data,
        transcript_segments=transcript_segments,
        participants=participants_data,
    )

    subject = f"Meeting summary: {meeting.title}"

    # Per-recipient isolation: one bad address must not block the rest.
    sent_to: list[str] = []
    failed: list[str] = []
    for recipient in recipients:
        try:
            result = send_email(
                meeting_id=meeting_id,
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                recipients=[recipient],
            )
            if result.get("status") in ("sent", "saved"):
                sent_to.append(recipient)
                await _record_notification(
                    meeting_id=meeting_id,
                    recipient_email=recipient,
                    subject=subject,
                    status=NotificationStatus.SENT,
                    error=None,
                )
            else:
                failed.append(recipient)
        except Exception as exc:  # noqa: BLE001
            failed.append(recipient)
            logger.warning(
                "meeting_email.recipient_failed",
                extra={
                    "meeting_id": meeting_id,
                    "recipient": recipient,
                    "error": str(exc),
                },
            )
            await _record_notification(
                meeting_id=meeting_id,
                recipient_email=recipient,
                subject=subject,
                status=NotificationStatus.FAILED,
                error=str(exc)[:2000],
            )

    if sent_to:
        await _record_email_job(
            meeting_id,
            JobStatus.SUCCESS,
            f"Sent to {len(sent_to)} recipient(s).",
        )
        logger.info(
            "meeting_email.sent",
            extra={"meeting_id": meeting_id, "recipients": len(sent_to)},
        )
        return {
            "status": "sent",
            "recipients": sent_to,
            "message": f"Sent to {len(sent_to)} recipient(s).",
        }

    # Every recipient failed (or none succeeded).
    error_text = f"All {len(failed)} recipient(s) failed: {', '.join(failed)}"
    await _record_email_job(meeting_id, JobStatus.FAILED, error_text)
    logger.warning(
        "meeting_email.all_failed",
        extra={"meeting_id": meeting_id, "recipients": failed},
    )
    return {"status": "failed", "recipients": failed, "message": error_text}
