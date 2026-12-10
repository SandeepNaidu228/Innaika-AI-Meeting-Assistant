"""Tests for FR-16: Per-Assignee Email Notifications.

We exercise two layers:
- ``app.services.notifications.send_per_assignee_emails`` (the hook) with
  a monkeypatched ``send_email`` so the test does not depend on SMTP.
- The read-only ``/api/notifications`` HTTP surface.

The hook is intentionally NOT wired into ``pipeline.py``; Phase 5's
LLM action-item extractor will call it.
"""

import io
from datetime import datetime

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    ActionItem,
    JobRun,
    JobType,
    Meeting,
    MeetingStatus,
    NotificationKind,
    NotificationStatus,
    User,
)
from app.services import emailer as emailer_module
from app.services.notifications import send_per_assignee_emails

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting_with_transcript(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "FR16 test"}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        await session.commit()
    return meeting_id


async def _add_user(name: str, email: str) -> User:
    factory = get_session_factory()
    async with factory() as session:
        user = User(name=name, email=email)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _add_action_item(
    meeting_id: str, task: str, owner_id: str | None, due_date: datetime | None = None
) -> str:
    factory = get_session_factory()
    async with factory() as session:
        item = ActionItem(
            meeting_id=meeting_id,
            task=task,
            owner_id=owner_id,
            due_date=due_date,
            status="OPEN",
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return item.id


# ---------------------------------------------------------------------------
# Service-layer tests (monkeypatched emailer)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fr16_hook_creates_one_notification_per_owned_item(
    client, monkeypatch
):
    """For every owned action item, a Notification is created with status SENT."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    bob = await _add_user("Bob", "bob@example.com")
    await _add_action_item(meeting_id, "Draft proposal", alice.id)
    await _add_action_item(meeting_id, "Review RFC", bob.id)
    # Unowned item — should be skipped, no notification created.
    await _add_action_item(meeting_id, "Unowned task", None)

    sent_payloads: list[dict] = []

    def _fake_send_email(meeting_id, subject, body_text, body_html, recipients):
        sent_payloads.append(
            {
                "meeting_id": meeting_id,
                "subject": subject,
                "recipients": list(recipients),
            }
        )
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    # The service imports `send_email` at module load time, so patch the
    # symbol in the notifications module's namespace too.
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)

    notifications = await send_per_assignee_emails(meeting_id)

    assert len(notifications) == 2
    statuses = sorted(n.status for n in notifications)
    assert statuses == [NotificationStatus.SENT, NotificationStatus.SENT]
    # The subject line per spec is "Action item assigned: <task>".
    subjects = sorted(n.subject for n in notifications)
    assert subjects == [
        "Action item assigned: Draft proposal",
        "Action item assigned: Review RFC",
    ]
    # Each call to send_email has exactly one recipient.
    assert all(len(p["recipients"]) == 1 for p in sent_payloads)
    assert sent_payloads[0]["recipients"] != sent_payloads[1]["recipients"]


@pytest.mark.asyncio
async def test_fr16_hook_failure_isolation(client, monkeypatch):
    """An SMTP failure for one recipient does NOT stop the others."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    bob = await _add_user("Bob", "bob@example.com")
    await _add_action_item(meeting_id, "A1", alice.id)
    await _add_action_item(meeting_id, "B1", bob.id)

    def _flaky_send_email(meeting_id, subject, body_text, body_html, recipients):
        if recipients == ["alice@example.com"]:
            raise RuntimeError("SMTP refused connection")
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _flaky_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _flaky_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    assert len(notifications) == 2
    by_email = {n.recipient_email: n for n in notifications}
    assert by_email["alice@example.com"].status == NotificationStatus.FAILED
    assert "SMTP refused connection" in (by_email["alice@example.com"].error_message or "")
    assert by_email["bob@example.com"].status == NotificationStatus.SENT


@pytest.mark.asyncio
async def test_fr16_hook_disk_fallback_marked_sent(client, monkeypatch):
    """When the emailer falls back to disk, the notification is still SENT."""
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    await _add_action_item(meeting_id, "Disk test", alice.id)

    def _disk_send_email(meeting_id, subject, body_text, body_html, recipients):
        return {"status": "saved", "delivered_via": "disk", "path": "/tmp/x.eml"}

    monkeypatch.setattr(emailer_module, "send_email", _disk_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _disk_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    assert len(notifications) == 1
    assert notifications[0].status == NotificationStatus.SENT
    assert notifications[0].sent_at is not None


@pytest.mark.asyncio
async def test_fr16_hook_unowned_items_produce_no_notifications(
    client, monkeypatch
):
    meeting_id = await _create_meeting_with_transcript(client)
    await _add_action_item(meeting_id, "Unowned1", None)
    await _add_action_item(meeting_id, "Unowned2", None)

    sent_payloads: list[dict] = []

    def _fake_send_email(*args, **kwargs):
        sent_payloads.append({"args": args, "kwargs": kwargs})
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    assert notifications == []
    assert sent_payloads == []


@pytest.mark.asyncio
async def test_fr16_hook_no_meeting_returns_empty(client, monkeypatch):
    notifications = await send_per_assignee_emails("does-not-exist")
    assert notifications == []


@pytest.mark.asyncio
async def test_fr16_hook_owner_without_email_is_skipped(client, monkeypatch):
    """If the User has no email address, the notification is SKIPPED."""
    meeting_id = await _create_meeting_with_transcript(client)
    # Add a user with an empty email.
    factory = get_session_factory()
    async with factory() as session:
        ghost = User(name="Ghost", email="")
        session.add(ghost)
        await session.commit()
        await session.refresh(ghost)
        ghost_id = ghost.id
    await _add_action_item(meeting_id, "Ghost task", ghost_id)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)

    notifications = await send_per_assignee_emails(meeting_id)
    assert len(notifications) == 1
    assert notifications[0].status == NotificationStatus.SKIPPED
    assert notifications[0].error_message is not None


@pytest.mark.asyncio
async def test_fr16_hook_records_audit_job_run(client, monkeypatch):
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    await _add_action_item(meeting_id, "Audited", alice.id)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)

    await send_per_assignee_emails(meeting_id)

    factory = get_session_factory()
    async with factory() as session:
        jobs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    notify_jobs = [j for j in jobs if j.job_type == JobType.NOTIFY]
    assert len(notify_jobs) == 1


# ---------------------------------------------------------------------------
# HTTP route tests (read-only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fr16_route_list_notifications_empty(client):
    response = await client.get("/api/notifications")
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total"] == 0


@pytest.mark.asyncio
async def test_fr16_route_list_notifications_filter_by_meeting(
    client, monkeypatch
):
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    await _add_action_item(meeting_id, "Task 1", alice.id)
    await _add_action_item(meeting_id, "Task 2", alice.id)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)
    await send_per_assignee_emails(meeting_id)

    response = await client.get(f"/api/notifications?meeting_id={meeting_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    for n in body["items"]:
        assert n["meeting_id"] == meeting_id
        assert n["kind"] == NotificationKind.ACTION_ITEM_ASSIGNED.value
        assert n["status"] == NotificationStatus.SENT.value


@pytest.mark.asyncio
async def test_fr16_route_list_notifications_filter_by_user(
    client, monkeypatch
):
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    bob = await _add_user("Bob", "bob@example.com")
    await _add_action_item(meeting_id, "For Alice", alice.id)
    await _add_action_item(meeting_id, "For Bob", bob.id)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)
    await send_per_assignee_emails(meeting_id)

    response = await client.get(f"/api/notifications?user_id={alice.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["user_id"] == alice.id


@pytest.mark.asyncio
async def test_fr16_route_get_notification_200(client, monkeypatch):
    meeting_id = await _create_meeting_with_transcript(client)
    alice = await _add_user("Alice", "alice@example.com")
    await _add_action_item(meeting_id, "Single", alice.id)

    def _fake_send_email(*args, **kwargs):
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(emailer_module, "send_email", _fake_send_email)
    from app.services import notifications as svc

    monkeypatch.setattr(svc, "send_email", _fake_send_email)
    notifications = await send_per_assignee_emails(meeting_id)
    notification_id = notifications[0].id

    response = await client.get(f"/api/notifications/{notification_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == notification_id
    assert body["recipient_email"] == "alice@example.com"
    assert body["kind"] == NotificationKind.ACTION_ITEM_ASSIGNED.value


@pytest.mark.asyncio
async def test_fr16_route_get_notification_404(client):
    response = await client.get(
        "/api/notifications/00000000-0000-0000-0000-000000000000"
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"
