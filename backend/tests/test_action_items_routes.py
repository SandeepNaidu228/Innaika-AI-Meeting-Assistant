"""HTTP route tests for the FR-9 Action Item endpoints.

Endpoints covered:
- ``GET  /api/meetings/{id}/action-items``
    200 with sorted items.
    200 with empty list on a meeting with no items.
    409 ``MEETING_NOT_READY`` on a non-READY meeting.
- ``POST /api/meetings/{id}/action-items``
    201 on a manual create with ``due_date_source="MANUAL"``.
    201 on a manual create with ``due_date_raw="next Friday"`` →
    ``due_date_source="NL_PARSER"``.
    400 on missing task.
- ``PATCH /api/meetings/{id}/action-items/{item_id}``
    200 on status update.
    200 on owner_id update.
    404 on unknown item id.
"""

from __future__ import annotations

import io
from datetime import datetime

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    DueDateSource,
    Meeting,
    MeetingStatus,
    User,
)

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


async def _create_ready_meeting(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "AC5 route"}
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


async def _create_uploaded_meeting(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "AC5 not ready"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _add_user(name: str, email: str) -> User:
    factory = get_session_factory()
    async with factory() as session:
        user = User(name=name, email=email)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _add_action_item(
    meeting_id: str,
    *,
    task: str = "Task",
    owner_id: str | None = None,
    due_date: datetime | None = None,
    due_date_source: DueDateSource = DueDateSource.MANUAL,
    status: ActionItemStatus = ActionItemStatus.OPEN,
) -> str:
    factory = get_session_factory()
    async with factory() as session:
        item = ActionItem(
            meeting_id=meeting_id,
            task=task,
            owner_id=owner_id,
            due_date=due_date,
            due_date_source=due_date_source,
            status=status,
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        return item.id


# ---------------------------------------------------------------------------
# GET /api/meetings/{id}/action-items
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_action_items_get_returns_items_sorted_by_due_date(client):
    """Spec: items sorted by ``due_date ASC NULLS LAST, created_at ASC``."""
    meeting_id = await _create_ready_meeting(client)
    # Three items with two due dates and one NULL.
    later_id = await _add_action_item(
        meeting_id, task="Later", due_date=datetime(2026, 9, 15)
    )
    no_due_id = await _add_action_item(meeting_id, task="NoDue")
    earlier_id = await _add_action_item(
        meeting_id, task="Earlier", due_date=datetime(2026, 7, 1)
    )

    response = await client.get(f"/api/meetings/{meeting_id}/action-items")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    ids = [it["id"] for it in body["items"]]
    # Sorted: earlier (2026-07-01) → later (2026-09-15) → no-due (NULLS LAST).
    assert ids == [earlier_id, later_id, no_due_id]


@pytest.mark.asyncio
async def test_action_items_get_meeting_with_no_items_returns_empty(client):
    meeting_id = await _create_ready_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/action-items")
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["status"] == "OK"


@pytest.mark.asyncio
async def test_action_items_get_409_when_meeting_not_ready(client):
    meeting_id = await _create_uploaded_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/action-items")
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_READY"
    assert body["error"]["details"]["status"] == "UPLOADED"


@pytest.mark.asyncio
async def test_action_items_get_404_for_unknown_meeting(client):
    response = await client.get(
        "/api/meetings/00000000-0000-0000-0000-000000000000/action-items"
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MEETING_NOT_FOUND"


# ---------------------------------------------------------------------------
# POST /api/meetings/{id}/action-items
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_action_items_post_creates_manual_item_with_manual_source(client):
    """Manual create (no ``due_date_raw``) → ``due_date_source="MANUAL"``."""
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Write the Q3 report."},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["task"] == "Write the Q3 report."
    assert body["status"] == "OPEN"
    assert body["due_date_source"] == "MANUAL"
    assert body["owner_id"] is None


@pytest.mark.asyncio
async def test_action_items_post_with_due_date_raw_uses_nl_parser(client):
    """``due_date_raw="next Friday"`` → ``due_date_source="NL_PARSER"``
    and ``due_date`` is set."""
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Submit the form.", "due_date_raw": "next Friday"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["due_date_source"] == "NL_PARSER"
    assert body["due_date"] is not None
    # The exact date depends on the wall clock; the spec only requires
    # that the parser returns a date for a well-formed phrase.
    datetime.fromisoformat(body["due_date"])


@pytest.mark.asyncio
async def test_action_items_post_with_owner_name_resolves_to_user(client):
    meeting_id = await _create_ready_meeting(client)
    alice = await _add_user("Alice Smith", "alice@example.com")
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Send the email.", "owner_name": "Alice"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["owner_id"] == alice.id
    assert body["owner_name_raw"] == "Alice"


@pytest.mark.asyncio
async def test_action_items_post_whitespace_task_returns_400(client):
    """A whitespace-only task is operationally missing and is rejected
    with 400 (the application-level ``INVALID_ACTION_ITEM`` check),
    not 422 (which is reserved for Pydantic validation)."""
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "   "},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_ACTION_ITEM"


@pytest.mark.asyncio
async def test_action_items_post_empty_task_returns_422(client):
    """An empty string trips the Pydantic ``min_length=1`` constraint
    → 422 ``VALIDATION_ERROR`` (the spec uses 400 for application-
    level rejection and 422 for schema validation)."""
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": ""},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_action_items_post_409_when_meeting_not_ready(client):
    meeting_id = await _create_uploaded_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Do the thing."},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MEETING_NOT_READY"


# ---------------------------------------------------------------------------
# PATCH /api/meetings/{id}/action-items/{item_id}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_action_items_patch_updates_status(client):
    meeting_id = await _create_ready_meeting(client)
    item_id = await _add_action_item(meeting_id, task="Finish the doc.")
    response = await client.patch(
        f"/api/meetings/{meeting_id}/action-items/{item_id}",
        json={"status": "DONE"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "DONE"
    assert body["task"] == "Finish the doc."


@pytest.mark.asyncio
async def test_action_items_patch_updates_owner_id(client):
    meeting_id = await _create_ready_meeting(client)
    alice = await _add_user("Alice", "alice@example.com")
    item_id = await _add_action_item(meeting_id, task="Owner change")
    response = await client.patch(
        f"/api/meetings/{meeting_id}/action-items/{item_id}",
        json={"owner_id": alice.id},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["owner_id"] == alice.id


@pytest.mark.asyncio
async def test_action_items_patch_404_on_unknown_item_id(client):
    meeting_id = await _create_ready_meeting(client)
    response = await client.patch(
        f"/api/meetings/{meeting_id}/action-items/00000000-0000-0000-0000-000000000000",
        json={"status": "DONE"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ACTION_ITEM_NOT_FOUND"


@pytest.mark.asyncio
async def test_action_items_patch_409_when_meeting_not_ready(client):
    meeting_id = await _create_uploaded_meeting(client)
    response = await client.patch(
        f"/api/meetings/{meeting_id}/action-items/anything",
        json={"status": "DONE"},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MEETING_NOT_READY"
