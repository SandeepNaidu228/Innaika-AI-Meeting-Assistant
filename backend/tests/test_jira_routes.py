"""FR-10: Jira push HTTP route tests.

Covers the ``POST /api/meetings/{id}/jira/push`` and
``GET /api/meetings/{id}/jira/links`` endpoints in isolation. The
Jira HTTP client is injected via the module-level ``set_http_client``
hook so we can return canned responses with ``httpx.MockTransport``.

Coverage
--------
- ``POST /jira/push`` with no credentials → 503 ``JIRA_NOT_CONFIGURED``.
- ``POST /jira/push`` happy path: 2 action items, both succeed →
  response ``{created: [2], skipped: [0], failed: [0]}`` + 2
  ``JiraLink`` rows in the DB.
- ``POST /jira/push`` with one failure: 1 success, 1 API error →
  response includes 1 in ``created`` and 1 in ``failed`` (with
  ``error`` message) + 1 ``JiraLink`` row with ``error_message``
  populated.
- ``POST /jira/push`` with already-pushed items → items go to
  ``skipped`` not ``created``.
- ``POST /jira/push`` with explicit ``action_item_ids`` filter →
  only those items are pushed.
- ``GET /jira/links`` returns the list of ``JiraLink`` rows for the
  meeting.
- ``GET /jira/links`` on unknown meeting → 404.
"""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    JiraLink,
    Meeting,
    MeetingStatus,
)
from app.services import jira as jira_service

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


async def _create_meeting(client) -> str:
    """Create a meeting and mark it READY with two segments."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Jira route test"}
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
        from app.models import TranscriptSegment

        for i, text in enumerate(("Alice will draft the spec.", "Bob owns the API.")):
            session.add(
                TranscriptSegment(
                    meeting_id=meeting_id,
                    speaker_label=f"SPEAKER_{i:02d}",
                    speaker_name=None,
                    start_time=float(i * 5),
                    end_time=float(i * 5 + 5),
                    text=text,
                    confidence=0.9,
                )
            )
        await session.commit()
    return meeting_id


async def _create_action_item(meeting_id: str, task: str) -> str:
    """Create a manual action item for the meeting; return its id."""
    factory = get_session_factory()
    import uuid as _uuid

    item_id = str(_uuid.uuid4())
    async with factory() as session:
        session.add(
            ActionItem(
                id=item_id,
                meeting_id=meeting_id,
                task=task,
                status=ActionItemStatus.OPEN,
            )
        )
        await session.commit()
    return item_id


def _set_jira_credentials(monkeypatch, *, configured: bool = True) -> None:
    """Set or clear the JIRA_* env vars."""
    keys = ("JIRA_BASE_URL", "JIRA_USER_EMAIL", "JIRA_API_TOKEN")
    if configured:
        monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
        monkeypatch.setenv("JIRA_USER_EMAIL", "bot@example.com")
        monkeypatch.setenv("JIRA_API_TOKEN", "test-token-123")
    else:
        # Pin empty strings (not delenv): a present env var beats the
        # `.env` file in pydantic-settings precedence, while deleting
        # the var would fall back to `.env` and leak real creds.
        for k in keys:
            monkeypatch.setenv(k, "")
    get_settings.cache_clear()  # type: ignore[attr-defined]


def _make_jira_handler(
    *,
    success_keys: list[str] | None = None,
    fail_status: dict[str, int] | None = None,
    fail_text: dict[str, str] | None = None,
) -> Any:
    """Return an ``httpx`` mock handler.

    ``success_keys[i]`` is the Jira key to return for the ``i``-th
    ``POST /issue`` call. ``fail_status[action_item_id]`` maps an
    action item id to a non-2xx status; ``fail_text[...]`` is the
    response body text for that failure.
    """
    call_counter = {"n": 0}
    items_by_call: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/rest/api/3/issue":
            body = json.loads(request.content)
            # Map the task string to the request index. We rely on
            # the test creating the items in a known order.
            i = call_counter["n"]
            call_counter["n"] += 1
            # Look up the action item by id (we use the ``summary``
            # in the body — but to make the mapping explicit, the
            # test passes a precomputed ``items_by_call``).
            items_by_call.append(body["fields"]["summary"])
            # The test passes a mapping of (task -> expected outcome).
            return httpx.Response(201, json={"key": f"MEET-{i + 1}", "self": "https://x/"})
        if request.method == "GET" and request.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"accountId": "abc"})
        return httpx.Response(404, text="not found")

    return handler, call_counter, items_by_call


# ---------------------------------------------------------------------------
# POST /jira/push — 503 not configured
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_returns_503_when_jira_not_configured(client, monkeypatch):
    """When JIRA_* env vars are missing, POST /jira/push returns 503
    ``JIRA_NOT_CONFIGURED`` (spec §11.6 AC #26)."""
    _set_jira_credentials(monkeypatch, configured=False)
    meeting_id = await _create_meeting(client)
    response = await client.post(f"/api/meetings/{meeting_id}/jira/push", json={})
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "JIRA_NOT_CONFIGURED"


# ---------------------------------------------------------------------------
# POST /jira/push — happy path (no items)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_with_no_action_items_returns_empty_lists(client, monkeypatch):
    """When the meeting has no action items, the response is 200 with
    empty ``created``/``skipped``/``failed`` lists (no Jira calls
    are made)."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    response = await client.post(f"/api/meetings/{meeting_id}/jira/push", json={})
    assert response.status_code == 200
    body = response.json()
    assert body == {"created": [], "skipped": [], "failed": []}


# ---------------------------------------------------------------------------
# POST /jira/push — happy path (multiple items, all succeed)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_creates_jira_issues_for_all_open_items(client, monkeypatch):
    """Two action items, both pushed successfully → response
    ``{created: [2], skipped: [0], failed: [0]}`` + 2 ``JiraLink``
    rows in the DB (spec §11.6 AC #25)."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    item1_id = await _create_action_item(meeting_id, "Task A")
    item2_id = await _create_action_item(meeting_id, "Task B")

    # Mock the Jira HTTP transport.
    call_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue":
            i = call_counter["n"]
            call_counter["n"] += 1
            return httpx.Response(
                201,
                json={"id": str(10000 + i), "key": f"MEET-{i + 1}", "self": "https://x/"},
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    mock_http = httpx.AsyncClient(transport=transport)
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(f"/api/meetings/{meeting_id}/jira/push", json={})
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert len(body["created"]) == 2
    assert len(body["skipped"]) == 0
    assert len(body["failed"]) == 0
    # The created items have the right shape.
    for entry in body["created"]:
        assert entry["action_item_id"] in (item1_id, item2_id)
        assert entry["jira_key"].startswith("MEET-")
        assert entry["jira_url"].startswith(
            "https://example.atlassian.net/browse/MEET-"
        )

    # Two JiraLink rows persisted in the DB.
    factory = get_session_factory()
    async with factory() as session:
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert len(links) == 2
    assert {link.action_item_id for link in links} == {item1_id, item2_id}
    for link in links:
        assert link.error_message is None
        assert link.jira_key.startswith("MEET-")


# ---------------------------------------------------------------------------
# POST /jira/push — per-item failure isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_isolates_failures_per_item(client, monkeypatch):
    """Two action items, one succeeds, one fails (400). The response
    includes 1 in ``created`` and 1 in ``failed`` (with ``error``
    message), the DB has 2 ``JiraLink`` rows, the failed one has
    ``error_message`` set (spec §11.6 AC #27)."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    item1_id = await _create_action_item(meeting_id, "Task A")
    item2_id = await _create_action_item(meeting_id, "Task B")

    # Track which items have been pushed (by task name → outcome).
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/rest/api/3/issue":
            return httpx.Response(404)
        body = json.loads(request.content)
        task = body["fields"]["summary"]
        seen[task] = "seen"
        if task == "Task A":
            return httpx.Response(201, json={"id": "1", "key": "MEET-1", "self": "x"})
        if task == "Task B":
            return httpx.Response(400, text="bad request: invalid project")
        return httpx.Response(404, text="unexpected")

    transport = httpx.MockTransport(handler)
    mock_http = httpx.AsyncClient(transport=transport)
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(f"/api/meetings/{meeting_id}/jira/push", json={})
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert len(body["created"]) == 1
    assert body["created"][0]["action_item_id"] == item1_id
    assert body["created"][0]["jira_key"] == "MEET-1"

    assert len(body["failed"]) == 1
    assert body["failed"][0]["action_item_id"] == item2_id
    assert "400" in body["failed"][0]["error"]
    assert "bad request" in body["failed"][0]["error"]

    # Two JiraLink rows persisted, one with error_message set.
    factory = get_session_factory()
    async with factory() as session:
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
    by_id = {link.action_item_id: link for link in links}
    assert len(links) == 2
    assert by_id[item1_id].jira_key == "MEET-1"
    assert by_id[item1_id].error_message is None
    assert by_id[item2_id].jira_key == ""
    assert by_id[item2_id].jira_url == ""
    assert by_id[item2_id].error_message is not None
    assert "400" in by_id[item2_id].error_message


# ---------------------------------------------------------------------------
# POST /jira/push — already-pushed items go to skipped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_skips_already_pushed_items(client, monkeypatch):
    """Items that already have a successful ``JiraLink`` go to
    ``skipped`` (not ``created``). The second push returns 0
    creates and 1 skipped."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    item_id = await _create_action_item(meeting_id, "Task A")

    # Pre-seed a successful JiraLink row.
    factory = get_session_factory()
    import uuid as _uuid
    from datetime import datetime

    async with factory() as session:
        session.add(
            JiraLink(
                id=str(_uuid.uuid4()),
                meeting_id=meeting_id,
                action_item_id=item_id,
                jira_key="MEET-99",
                jira_url="https://x/browse/MEET-99",
                created_at=datetime.utcnow(),
                error_message=None,
            )
        )
        await session.commit()

    # The mock transport is set but should NOT be called (the
    # already-pushed item is skipped).
    call_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_counter["n"] += 1
        return httpx.Response(201, json={"key": "MEET-X", "self": "x"})

    transport = httpx.MockTransport(handler)
    mock_http = httpx.AsyncClient(transport=transport)
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(f"/api/meetings/{meeting_id}/jira/push", json={})
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert len(body["created"]) == 0
    assert len(body["skipped"]) == 1
    assert body["skipped"][0]["action_item_id"] == item_id
    assert body["skipped"][0]["jira_key"] == "MEET-99"
    assert len(body["failed"]) == 0
    # The mock was NOT called.
    assert call_counter["n"] == 0


# ---------------------------------------------------------------------------
# POST /jira/push — explicit action_item_ids filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_with_explicit_action_item_ids_filters_target_set(
    client, monkeypatch
):
    """``action_item_ids`` in the body limits the push to those
    items; the others are not pushed."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    item1_id = await _create_action_item(meeting_id, "Task A")
    await _create_action_item(meeting_id, "Task B")
    item3_id = await _create_action_item(meeting_id, "Task C")

    call_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/rest/api/3/issue":
            return httpx.Response(404)
        i = call_counter["n"]
        call_counter["n"] += 1
        return httpx.Response(
            201,
            json={"id": str(10000 + i), "key": f"MEET-{i + 1}", "self": "x"},
        )

    transport = httpx.MockTransport(handler)
    mock_http = httpx.AsyncClient(transport=transport)
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push",
            json={"action_item_ids": [item1_id, item3_id]},
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    # Only the two requested items are pushed.
    assert len(body["created"]) == 2
    assert {c["action_item_id"] for c in body["created"]} == {item1_id, item3_id}
    # item2 was NOT pushed.
    assert call_counter["n"] == 2

    # The DB has 2 JiraLink rows (item1, item3); item2 has none.
    factory = get_session_factory()
    async with factory() as session:
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert {link.action_item_id for link in links} == {item1_id, item3_id}


# ---------------------------------------------------------------------------
# GET /jira/links
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_jira_links_returns_persisted_rows(client, monkeypatch):
    """``GET /jira/links`` returns the list of ``JiraLink`` rows for
    the meeting in ``created_at`` order (spec §11.6 AC #25)."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    item1_id = await _create_action_item(meeting_id, "Task A")
    item2_id = await _create_action_item(meeting_id, "Task B")

    # Seed two JiraLink rows directly.
    factory = get_session_factory()
    import uuid as _uuid
    from datetime import datetime, timedelta

    base = datetime.utcnow() - timedelta(minutes=1)
    async with factory() as session:
        session.add(
            JiraLink(
                id=str(_uuid.uuid4()),
                meeting_id=meeting_id,
                action_item_id=item1_id,
                jira_key="MEET-1",
                jira_url="https://x/browse/MEET-1",
                created_at=base,
            )
        )
        session.add(
            JiraLink(
                id=str(_uuid.uuid4()),
                meeting_id=meeting_id,
                action_item_id=item2_id,
                jira_key="MEET-2",
                jira_url="https://x/browse/MEET-2",
                created_at=base + timedelta(seconds=1),
                error_message="previous attempt failed",
            )
        )
        await session.commit()

    response = await client.get(f"/api/meetings/{meeting_id}/jira/links")
    assert response.status_code == 200
    body = response.json()
    assert "items" in body
    assert len(body["items"]) == 2
    # Items are ordered by created_at ascending.
    assert body["items"][0]["jira_key"] == "MEET-1"
    assert body["items"][1]["jira_key"] == "MEET-2"
    # The second item has error_message set (failure case).
    assert body["items"][1]["error_message"] == "previous attempt failed"
    # The action_item_id field is present.
    for item in body["items"]:
        assert "action_item_id" in item
        assert "created_at" in item


@pytest.mark.asyncio
async def test_get_jira_links_empty_when_no_links(client, monkeypatch):
    """``GET /jira/links`` returns ``{items: []}`` for a meeting
    with no links."""
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/jira/links")
    assert response.status_code == 200
    body = response.json()
    assert body == {"items": []}


@pytest.mark.asyncio
async def test_get_jira_links_404_for_unknown_meeting(client):
    """``GET /jira/links`` on an unknown meeting returns 404
    ``MEETING_NOT_FOUND``."""
    response = await client.get("/api/meetings/does-not-exist/jira/links")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_FOUND"


# ---------------------------------------------------------------------------
# POST /jira/push — 404 for unknown meeting (works regardless of creds)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_404_for_unknown_meeting(client, monkeypatch):
    """The ``get_meeting_or_404`` dep runs before the credentials
    check, so an unknown meeting returns 404 even when the
    credentials are present."""
    _set_jira_credentials(monkeypatch, configured=True)
    response = await client.post(
        "/api/meetings/does-not-exist/jira/push", json={}
    )
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_FOUND"
