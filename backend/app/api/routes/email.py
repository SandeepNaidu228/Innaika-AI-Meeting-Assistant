import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_meeting_or_404
from app.db import get_db
from app.models import (
    ActionItem,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    Participant,
    Summary,
    TranscriptSegment,
)
from app.schemas.email import EmailRequest, EmailResponse
from app.services.emailer import (
    EmailDeliveryError,
    render_action_items_table,
    render_meeting_email,
    send_email,
)

logger = logging.getLogger("ama.routes.email")

router = APIRouter(prefix="/api/meetings", tags=["email"])


def _decode_list(value: str | None) -> list[str]:
    """Decode a JSON-encoded list field stored on the Summary row."""
    import json

    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    return []


@router.post(
    "/{meeting_id}/email",
    response_model=EmailResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def email_meeting(
    payload: EmailRequest,
    meeting: Meeting = Depends(get_meeting_or_404),
    session: AsyncSession = Depends(get_db),
) -> EmailResponse:
    recipients: list[str] = []
    if payload.recipients:
        recipients = [r for r in payload.recipients if r]
    else:
        parts = (
            await session.execute(
                select(Participant).where(
                    Participant.meeting_id == meeting.id,
                    Participant.email.is_not(None),
                )
            )
        ).scalars().all()
        recipients = [p.email for p in parts if p.email]

    if not recipients:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "NO_RECIPIENTS",
                "message": "No recipients available",
                "details": {},
            },
        )

    # Fetch meeting summary
    summary = (
        await session.execute(
            select(Summary).where(Summary.meeting_id == meeting.id)
        )
    ).scalar_one_or_none()

    # Fetch action items
    action_items = (
        await session.execute(
            select(ActionItem)
            .where(ActionItem.meeting_id == meeting.id)
            .order_by(ActionItem.created_at)
        )
    ).scalars().all()

    # Format summary text + structured data for the rich HTML email
    summary_data: dict = {}
    if summary and summary.executive_summary:
        summary_parts = []
        if summary.executive_summary:
            summary_parts.append(summary.executive_summary)
        if summary.key_points:
            summary_parts.append(f"\nKey Points:\n{summary.key_points}")
        if summary.decisions:
            summary_parts.append(f"\nDecisions:\n{summary.decisions}")
        if summary.next_steps:
            summary_parts.append(f"\nNext Steps:\n{summary.next_steps}")
        summary_text = "\n".join(summary_parts) if summary_parts else None
        summary_data = {
            "executive_summary": summary.executive_summary or "",
            "key_points": _decode_list(summary.key_points),
            "decisions": _decode_list(summary.decisions),
            "risks": _decode_list(summary.risks),
            "next_steps": _decode_list(summary.next_steps),
        }
    else:
        summary_text = None

    # Format action items text + structured data
    if action_items:
        action_items_parts = []
        action_items_data = []
        for idx, item in enumerate(action_items, 1):
            owner = item.owner_name_raw or "Unassigned"
            due_date = item.due_date.strftime("%Y-%m-%d") if item.due_date else "No due date"
            action_items_parts.append(
                f"{idx}. {item.task}\n"
                f"   Owner: {owner}\n"
                f"   Due: {due_date}\n"
                f"   Status: {item.status.value}"
            )
            action_items_data.append(
                {
                    "task": item.task,
                    "owner": owner,
                    "due": due_date,
                    "status": item.status.value,
                }
            )
        action_items_text = "\n\n".join(action_items_parts)
        action_items_html = render_action_items_table(action_items_data)
    else:
        action_items_text = None
        action_items_html = None
        action_items_data = []

    segs = (
        await session.execute(
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id == meeting.id)
            .order_by(TranscriptSegment.start_time)
        )
    ).scalars().all()
    transcript_text = "\n".join(
        f"[{s.speaker_label}] {s.text}" for s in segs
    )
    if len(transcript_text) > 25000:
        transcript_text = transcript_text[:25000] + "\n... (truncated)"
    transcript_segments = [
        {
            "speaker_label": s.speaker_label,
            "text": s.text,
            "start_time": s.start_time,
            "end_time": s.end_time,
        }
        for s in segs
    ]

    participants = (
        await session.execute(
            select(Participant)
            .where(Participant.meeting_id == meeting.id)
            .order_by(Participant.name)
        )
    ).scalars().all()
    participants_data = [
        {"name": p.name, "email": p.email} for p in participants
    ]

    view_url = f"http://localhost:5173/meetings/{meeting.id}"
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
        summary=summary_data,
        action_items=action_items_data,
        transcript_segments=transcript_segments,
        participants=participants_data,
    )

    subject = payload.subject or f"Meeting summary: {meeting.title}"
    try:
        result = send_email(
            meeting_id=meeting.id,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            recipients=recipients,
        )
    except EmailDeliveryError as exc:
        job = JobRun(
            meeting_id=meeting.id,
            job_type=JobType.EMAIL,
            status=JobStatus.FAILED,
            error_message=str(exc),
        )
        session.add(job)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "code": "EMAIL_DELIVERY_FAILED",
                "message": str(exc),
                "details": {},
            },
        ) from exc

    job = JobRun(
        meeting_id=meeting.id,
        job_type=JobType.EMAIL,
        status=JobStatus.SUCCESS,
    )
    session.add(job)
    await session.commit()

    return EmailResponse(
        status=result["status"],
        recipients=recipients,
        delivered_via=result["delivered_via"],
        path=result.get("path") or None,
        message="Email queued" if result["delivered_via"] == "smtp" else "Saved to disk",
    )
