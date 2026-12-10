"""Phase 6 acceptance tests pinning spec §11.6 AC #25-#27.

Coverage matrix for §11.6:

- AC #25: ``POST /api/meetings/{id}/jira/push`` creates a Jira issue
  per item via the REST API v3. ``GET /api/meetings/{id}/jira/links``
  returns the stored ``JiraLink`` rows. The response shape is
  ``{created: [...], skipped: [...], failed: [{action_item_id, error}]}``.

- AC #26: With ``JIRA_*`` env vars absent, the endpoint returns 503
  ``JIRA_NOT_CONFIGURED``. The scheduled auto-push job no-ops with a
  SKIPPED ``JobRun``.

- AC #27: A failed single-item Jira call records ``error_message`` on
  the ``JiraLink`` row and continues with the rest. The response
  includes ``failed: [{action_item_id, error}]``.

Pipeline hook coverage
----------------------
- With ``JIRA_AUTO_PUSH=true`` and credentials present, the hook
  calls ``create_issue`` for each ``OPEN`` item with no successful
  ``JiraLink``.
- With ``JIRA_AUTO_PUSH=false`` (default), the hook is a no-op (the
  pipeline does not invoke it).
- With credentials absent, the hook writes a
  ``JobRun(JIRA, FAILED, "SKIPPED: Jira not configured")`` and returns
  without crashing.
"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    JiraLink,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    TranscriptSegment,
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


async def _create_ready_meeting(client, *, title: str = "P6 AC") -> str:
    """Create a meeting, mark it READY, attach one segment."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": title}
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
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                speaker_name=None,
                start_time=0.0,
                end_time=5.0,
                text="Alice will draft the spec.",
                confidence=0.9,
            )
        )
        await session.commit()
    return meeting_id


async def _add_action_items(meeting_id: str, *tasks: str) -> list[str]:
    """Create ``OPEN`` action items for the meeting; return their ids."""
    import uuid as _uuid
    from datetime import datetime

    factory = get_session_factory()
    item_ids: list[str] = []
    async with factory() as session:
        for task in tasks:
            item_id = str(_uuid.uuid4())
            item_ids.append(item_id)
            session.add(
                ActionItem(
                    id=item_id,
                    meeting_id=meeting_id,
                    task=task,
                    status=ActionItemStatus.OPEN,
                    created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(),
                )
            )
        await session.commit()
    return item_ids


def _set_jira_credentials(monkeypatch, *, configured: bool = True) -> None:
    """Set or clear the JIRA_* env vars + clear the lru_cache."""
    if configured:
        monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
        monkeypatch.setenv("JIRA_USER_EMAIL", "bot@example.com")
        monkeypatch.setenv("JIRA_API_TOKEN", "test-token-123")
    else:
        # Pin empty strings (not delenv): a present env var beats the
        # `.env` file in pydantic-settings precedence, while deleting
        # the var would fall back to `.env` and leak real creds.
        monkeypatch.setenv("JIRA_BASE_URL", "")
        monkeypatch.setenv("JIRA_USER_EMAIL", "")
        monkeypatch.setenv("JIRA_API_TOKEN", "")
    get_settings.cache_clear()  # type: ignore[attr-defined]


def _mock_jira_http(*, success_keys: list[str] | None = None) -> httpx.AsyncClient:
    """Return an ``httpx.AsyncClient`` that mocks the Jira REST API.
    Each ``POST /rest/api/3/issue`` call returns a 201 with the next
    key from ``success_keys`` (or ``MEET-N`` if exhausted).
    """
    counter = {"n": 0}
    keys = success_keys or []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue":
            i = counter["n"]
            counter["n"] += 1
            key = keys[i] if i < len(keys) else f"MEET-{i + 1}"
            return httpx.Response(201, json={"id": str(10000 + i), "key": key, "self": "https://x/"})
        if request.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"accountId": "abc"})
        return httpx.Response(404, text="not found")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# AC #25: POST creates issues; GET returns stored links; response shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac25_post_creates_issues_and_get_returns_links(
    client, monkeypatch
):
    """AC #25: ``POST /jira/push`` creates a Jira issue per item via
    the REST API v3. ``GET /jira/links`` returns the stored
    ``JiraLink`` rows. The response shape is
    ``{created, skipped, failed}``.
    """
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_ready_meeting(client)
    item_ids = await _add_action_items(meeting_id, "Task A", "Task B")

    mock_http = _mock_jira_http()
    jira_service.set_http_client(mock_http)
    try:
        # 1) POST creates the issues.
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push", json={}
        )
        assert response.status_code == 200
        body = response.json()
        # Response shape exactly: {created, skipped, failed}.
        assert set(body.keys()) == {"created", "skipped", "failed"}
        assert len(body["created"]) == 2
        assert len(body["skipped"]) == 0
        assert len(body["failed"]) == 0

        # 2) GET returns the stored links.
        response = await client.get(f"/api/meetings/{meeting_id}/jira/links")
        assert response.status_code == 200
        links_body = response.json()
        assert "items" in links_body
        assert len(links_body["items"]) == 2
        for link in links_body["items"]:
            # Each link has the FR-10 shape: id, meeting_id,
            # action_item_id, jira_key, jira_url, created_at,
            # error_message.
            for key in (
                "id",
                "meeting_id",
                "action_item_id",
                "jira_key",
                "jira_url",
                "created_at",
                "error_message",
            ):
                assert key in link, f"missing key in response: {key}"
        assert {link["action_item_id"] for link in links_body["items"]} == set(
            item_ids
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)


# ---------------------------------------------------------------------------
# AC #26: missing creds → 503; pipeline no-op with SKIPPED JobRun
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac26_push_returns_503_when_credentials_missing(client, monkeypatch):
    """AC #26: With ``JIRA_*`` env vars absent, the endpoint returns
    503 ``JIRA_NOT_CONFIGURED``."""
    _set_jira_credentials(monkeypatch, configured=False)
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/jira/push", json={}
    )
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "JIRA_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_ac26_pipeline_hook_writes_skipped_job_run_when_not_configured(
    client, monkeypatch
):
    """AC #26: The scheduled auto-push job no-ops with a SKIPPED
    ``JobRun(JIRA, FAILED, "SKIPPED: Jira not configured")`` when
    credentials are absent.

    We invoke the hook directly (the pipeline wiring is pinned
    separately below) and assert the JobRun is written.
    """
    _set_jira_credentials(monkeypatch, configured=False)
    meeting_id = await _create_ready_meeting(client)

    from app.pipeline import _run_jira_push_after_action_items

    await _run_jira_push_after_action_items(meeting_id)

    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    jira_runs = [r for r in runs if r.job_type == JobType.JIRA]
    assert len(jira_runs) == 1
    assert jira_runs[0].status == JobStatus.FAILED
    assert "SKIPPED" in (jira_runs[0].error_message or "")
    assert "Jira not configured" in (jira_runs[0].error_message or "")


# ---------------------------------------------------------------------------
# AC #27: per-item failure isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac27_per_item_failure_isolation(client, monkeypatch):
    """AC #27: A failed single-item Jira call records ``error_message``
    on the ``JiraLink`` row and continues with the rest. The response
    includes ``failed: [{action_item_id, error}]``.
    """
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_ready_meeting(client)
    item1_id, item2_id, item3_id = await _add_action_items(
        meeting_id, "Task A", "Task B", "Task C"
    )

    # Mock: Task A succeeds, Task B fails (400), Task C succeeds.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue":
            body = json.loads(request.content)
            task = body["fields"]["summary"]
            if task == "Task A":
                return httpx.Response(201, json={"id": "1", "key": "MEET-A", "self": "x"})
            if task == "Task B":
                return httpx.Response(400, text="bad request: invalid project")
            if task == "Task C":
                return httpx.Response(201, json={"id": "3", "key": "MEET-C", "self": "x"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push", json={}
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    body = response.json()
    # 1) The response shape: 2 created, 0 skipped, 1 failed.
    assert len(body["created"]) == 2
    assert len(body["skipped"]) == 0
    assert len(body["failed"]) == 1
    # 2) The failed entry has the right shape.
    failed_entry = body["failed"][0]
    assert failed_entry["action_item_id"] == item2_id
    assert "error" in failed_entry
    assert "400" in failed_entry["error"]
    # 3) The created entries are for item1 and item3 (in some order).
    created_ids = {c["action_item_id"] for c in body["created"]}
    assert created_ids == {item1_id, item3_id}

    # 4) The DB has 3 JiraLink rows: 2 successful, 1 with
    #    error_message set.
    factory = get_session_factory()
    async with factory() as session:
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
    by_id = {link.action_item_id: link for link in links}
    assert len(links) == 3
    # Successful items have a real jira_key, no error_message.
    assert by_id[item1_id].jira_key == "MEET-A"
    assert by_id[item1_id].error_message is None
    assert by_id[item3_id].jira_key == "MEET-C"
    assert by_id[item3_id].error_message is None
    # Failed item has empty key/url, error_message populated.
    assert by_id[item2_id].jira_key == ""
    assert by_id[item2_id].jira_url == ""
    assert by_id[item2_id].error_message is not None
    assert "400" in by_id[item2_id].error_message


# ---------------------------------------------------------------------------
# Pipeline hook tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pipeline_hook_runs_create_issue_per_open_item(
    client, monkeypatch
):
    """With ``JIRA_AUTO_PUSH=true`` + credentials present, the hook
    calls ``create_issue`` for each ``OPEN`` item with no
    successful ``JiraLink``."""
    _set_jira_credentials(monkeypatch, configured=True)
    monkeypatch.setattr(
        "app.pipeline._run_action_items_after_summary",
        _noop_hook_for_phase6,
    )
    # Use the helper to flip the env var; the pipeline reads the
    # setting at call time, so a monkeypatch of the settings object
    # would be brittle.
    settings = get_settings()
    original = settings.jira_auto_push
    settings.jira_auto_push = True

    try:
        meeting_id = await _create_ready_meeting(client)
        await _add_action_items(meeting_id, "Task A", "Task B")

        # Mock create_issue to count calls + return success.
        from app.services import jira as jira_module

        call_ids: list[str] = []

        async def _spy_create_issue(self, action_item, *, project_key=None):
            call_ids.append(action_item.id)
            return ("MEET-X", "https://x/browse/MEET-X")

        # Patch the bound method on the JiraClient class.
        monkeypatch.setattr(
            jira_module.JiraClient, "create_issue", _spy_create_issue
        )

        from app.pipeline import _run_jira_push_after_action_items

        await _run_jira_push_after_action_items(meeting_id)

        # 2 items, 2 calls.
        assert len(call_ids) == 2

        # 2 JiraLink rows persisted.
        factory = get_session_factory()
        async with factory() as session:
            links = (
                await session.execute(
                    select(JiraLink).where(JiraLink.meeting_id == meeting_id)
                )
            ).scalars().all()
        assert len(links) == 2
        for link in links:
            assert link.jira_key == "MEET-X"
            assert link.error_message is None

        # A SUCCESS ``JobRun(JIRA)`` was written.
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(
                        JobRun.meeting_id == meeting_id,
                        JobRun.job_type == JobType.JIRA,
                    )
                )
            ).scalars().all()
        assert len(runs) == 1
        assert runs[0].status == JobStatus.SUCCESS
    finally:
        settings.jira_auto_push = original


@pytest.mark.asyncio
async def test_pipeline_hook_is_noop_when_jira_auto_push_false(
    client, monkeypatch
):
    """With ``JIRA_AUTO_PUSH=false`` (default), the pipeline does
    NOT call ``_run_jira_push_after_action_items``. This pins the
    pipeline guard (parity with the summary / action-items guards).
    """
    from app.config import get_settings
    from app.pipeline import run_pipeline

    settings = get_settings()
    original = settings.jira_auto_push
    settings.jira_auto_push = False

    try:
        monkeypatch.setattr(
            "app.pipeline._run_action_items_after_summary",
            _noop_hook_for_phase6,
        )

        call_log: list[str] = []

        async def _spy(meeting_id: str) -> None:
            call_log.append(meeting_id)

        # Patch the Jira hook to a spy.
        monkeypatch.setattr(
            "app.pipeline._run_jira_push_after_action_items", _spy
        )

        # Set the meeting to PROCESSING so the pipeline can run it.
        meeting_id = await _create_ready_meeting(client)
        factory = get_session_factory()
        async with factory() as session:
            meeting = (
                await session.execute(
                    select(Meeting).where(Meeting.id == meeting_id)
                )
            ).scalar_one()
            meeting.status = MeetingStatus.PROCESSING
            await session.commit()

        # Patch the pipeline internals so it short-circuits to the
        # post-READY hooks.
        async def _noop_inner(*args, **kwargs):
            return None

        async def _noop_summary(meeting_id):
            return None

        monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
        monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)

        await run_pipeline(meeting_id)

        # The Jira hook was NOT called.
        assert call_log == []
    finally:
        settings.jira_auto_push = original


@pytest.mark.asyncio
async def test_pipeline_hook_is_noop_when_jira_auto_push_true_but_no_creds(
    client, monkeypatch
):
    """With ``JIRA_AUTO_PUSH=true`` but credentials absent, the hook
    writes a SKIPPED ``JobRun(JIRA, FAILED, "SKIPPED: Jira not
    configured")`` and returns."""
    _set_jira_credentials(monkeypatch, configured=False)
    settings = get_settings()
    original = settings.jira_auto_push
    settings.jira_auto_push = True

    try:
        meeting_id = await _create_ready_meeting(client)
        from app.pipeline import _run_jira_push_after_action_items

        await _run_jira_push_after_action_items(meeting_id)

        factory = get_session_factory()
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(
                        JobRun.meeting_id == meeting_id,
                        JobRun.job_type == JobType.JIRA,
                    )
                )
            ).scalars().all()
        assert len(runs) == 1
        assert runs[0].status == JobStatus.FAILED
        assert "SKIPPED" in (runs[0].error_message or "")
    finally:
        settings.jira_auto_push = original


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _noop_hook_for_phase6(meeting_id: str) -> None:
    """No-op stand-in for ``_run_action_items_after_summary`` used by
    the pipeline-hook tests above (so we don't have to mock Ollama).
    """
    return None
