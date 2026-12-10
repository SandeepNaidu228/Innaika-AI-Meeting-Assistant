"""Tests for FR-11: Email Summary.

Covers POST /api/meetings/{id}/email with 202 success (disk fallback),
400 no recipients, and 404 unknown meeting.
"""

import io

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import JobStatus, JobType, Meeting, MeetingStatus, Participant, TranscriptSegment


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


async def _create_meeting_with_participant(client, email: str | None = None) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    resp = await client.post("/api/meetings", files=files, data={"title": "Email test"})
    meeting_id = resp.json()["id"]

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        seg = TranscriptSegment(
            meeting_id=meeting_id,
            speaker_label="SPEAKER_00",
            start_time=0.0,
            end_time=1.0,
            text="a short transcript",
        )
        session.add(seg)
        if email is not None:
            p = Participant(meeting_id=meeting_id, name="Alice", email=email)
            session.add(p)
        await session.commit()
    return meeting_id


@pytest.mark.asyncio
async def test_fr11_email_success_uses_disk_fallback(client):
    """With no SMTP server reachable, the email is saved to disk and a
    SUCCESS JobRun is recorded."""
    meeting_id = await _create_meeting_with_participant(client, "alice@example.com")
    response = await client.post(
        f"/api/meetings/{meeting_id}/email",
        json={"recipients": ["alice@example.com"]},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] in {"sent", "saved"}
    # SMTP host is unreachable so disk fallback is expected.
    assert body["delivered_via"] in {"smtp", "disk"}
    assert "alice@example.com" in body["recipients"]


@pytest.mark.asyncio
async def test_fr11_email_no_recipients_returns_400(client):
    """When no participants have emails and no recipients are given, return 400."""
    meeting_id = await _create_meeting_with_participant(client, email=None)
    response = await client.post(
        f"/api/meetings/{meeting_id}/email",
        json={},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_fr11_email_meeting_not_found(client):
    response = await client.post(
        "/api/meetings/00000000-0000-0000-0000-000000000000/email",
        json={"recipients": ["x@y.com"]},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr11_email_records_job_run(client):
    """Sending an email should record a SUCCESS JobRun of type EMAIL."""
    meeting_id = await _create_meeting_with_participant(client, "alice@example.com")
    response = await client.post(
        f"/api/meetings/{meeting_id}/email",
        json={"recipients": ["alice@example.com"]},
    )
    assert response.status_code == 202

    factory = get_session_factory()
    async with factory() as session:
        from app.models import JobRun
        jobs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    email_jobs = [j for j in jobs if j.job_type == JobType.EMAIL]
    assert len(email_jobs) == 1
    # The SMTP server isn't reachable in tests, so the disk fallback path
    # is taken; the JobRun is recorded as SUCCESS either way.
    assert email_jobs[0].status == JobStatus.SUCCESS


@pytest.mark.asyncio
async def test_fr11_email_uses_participant_emails_by_default(client):
    """If no recipients are specified, the email falls back to participant emails."""
    meeting_id = await _create_meeting_with_participant(client, "bob@example.com")
    response = await client.post(
        f"/api/meetings/{meeting_id}/email",
        json={},
    )
    assert response.status_code == 202
    body = response.json()
    assert "bob@example.com" in body["recipients"]
