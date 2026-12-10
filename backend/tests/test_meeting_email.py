"""Tests for the automatic full-meeting summary email hook
(``app.services.meeting_email.send_meeting_summary_email``).

- Sends one digest email per meeting (SMTP stubbed; the real code
  falls back to disk when no SMTP server is reachable).
- Idempotent: a second call after a SUCCESS ``JobRun(EMAIL)`` is a
  no-op.
- No recipients → SKIPPED ``JobRun(EMAIL)``, no send attempted.
"""

from __future__ import annotations

import io
import json
from datetime import datetime

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Notification,
    NotificationStatus,
    Participant,
    Summary,
    TranscriptSegment,
)
from app.services import meeting_email as meeting_email_module


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting_with_participant(
    client,
    *,
    email: str = "alice@example.com",
) -> str:
    files = {"file": ("sample.wav", io.BytesIO(_wav_bytes()), "audio/wav")}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Digest test"}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        meeting.duration_seconds = 60.0
        meeting.language = "en"
        session.add(
            Participant(
                meeting_id=meeting_id, name="Alice", email=email,
            )
        )
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=5.0,
                text="Alice will draft the spec.",
                confidence=0.9,
            )
        )
        session.add(
            Summary(
                id=f"sum-{meeting_id[:8]}",
                meeting_id=meeting_id,
                executive_summary="The team agreed to ship.",
                key_points=json.dumps(["k"]),
                decisions=json.dumps([]),
                risks=json.dumps([]),
                next_steps=json.dumps([]),
                model="llama3:8b",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        await session.commit()
    return meeting_id


@pytest.mark.asyncio
async def test_send_meeting_summary_email_sends_and_records(
    client, monkeypatch
):
    """The hook sends one digest email, records a SUCCESS
    ``JobRun(EMAIL)`` and a SENT ``Notification``."""
    meeting_id = await _create_meeting_with_participant(client)

    calls: list[dict] = []

    def _fake_send_email(**kwargs):
        calls.append(kwargs)
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(meeting_email_module, "send_email", _fake_send_email)

    result = await meeting_email_module.send_meeting_summary_email(meeting_id)

    assert result["status"] == "sent"
    assert result["recipients"] == ["alice@example.com"]
    assert len(calls) == 1
    body_text = calls[0]["body_text"]
    assert "The team agreed to ship." in body_text  # summary section
    assert "Alice will draft the spec." in body_text  # transcript section
    assert "Digest test" in body_text  # meeting title

    factory = get_session_factory()
    async with factory() as session:
        jobs = (
            await session.execute(
                select(JobRun).where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMAIL,
                )
            )
        ).scalars().all()
        notifications = (
            await session.execute(
                select(Notification).where(Notification.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert len(jobs) == 1
    assert jobs[0].status == JobStatus.SUCCESS
    assert len(notifications) == 1
    assert notifications[0].status == NotificationStatus.SENT


@pytest.mark.asyncio
async def test_send_meeting_summary_email_is_idempotent(
    client, monkeypatch
):
    """A second call after a SUCCESS ``JobRun(EMAIL)`` skips the send."""
    meeting_id = await _create_meeting_with_participant(client)

    calls: list[dict] = []

    def _fake_send_email(**kwargs):
        calls.append(kwargs)
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(meeting_email_module, "send_email", _fake_send_email)

    first = await meeting_email_module.send_meeting_summary_email(meeting_id)
    assert first["status"] == "sent"
    second = await meeting_email_module.send_meeting_summary_email(meeting_id)
    assert second["status"] == "skipped"
    assert len(calls) == 1, "email must be sent exactly once"

    factory = get_session_factory()
    async with factory() as session:
        jobs = (
            await session.execute(
                select(JobRun).where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMAIL,
                )
            )
        ).scalars().all()
    assert len(jobs) == 1


@pytest.mark.asyncio
async def test_send_meeting_summary_email_skips_when_no_recipients(
    client, monkeypatch
):
    """No participants with an email → SKIPPED JobRun(EMAIL) and no
    send attempt."""
    meeting_id = await _create_meeting_with_participant(
        client, email=""
    )

    calls: list[dict] = []

    def _fake_send_email(**kwargs):
        calls.append(kwargs)
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(meeting_email_module, "send_email", _fake_send_email)

    result = await meeting_email_module.send_meeting_summary_email(meeting_id)

    assert result["status"] == "skipped"
    assert calls == []

    factory = get_session_factory()
    async with factory() as session:
        jobs = (
            await session.execute(
                select(JobRun).where(
                    JobRun.meeting_id == meeting_id,
                    JobRun.job_type == JobType.EMAIL,
                )
            )
        ).scalars().all()
    assert len(jobs) == 1
    assert "SKIPPED" in (jobs[0].error_message or "")


@pytest.mark.asyncio
async def test_meeting_email_uses_email_auto_recipients_override(
    client, monkeypatch
):
    """``EMAIL_AUTO_RECIPIENTS`` overrides the participant list."""
    from app.config import get_settings

    settings = get_settings()
    original = settings.email_auto_recipients
    settings.email_auto_recipients = "bob@example.com, carol@example.com"
    try:
        meeting_id = await _create_meeting_with_participant(client)

        calls: list[dict] = []

        def _fake_send_email(**kwargs):
            calls.append(kwargs)
            return {"status": "sent", "delivered_via": "smtp", "path": ""}

        monkeypatch.setattr(meeting_email_module, "send_email", _fake_send_email)

        result = await meeting_email_module.send_meeting_summary_email(meeting_id)

        assert result["status"] == "sent"
        recipients = [c["recipients"][0] for c in calls]
        assert sorted(recipients) == ["bob@example.com", "carol@example.com"]
    finally:
        settings.email_auto_recipients = original
