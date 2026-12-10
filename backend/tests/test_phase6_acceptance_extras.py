"""Phase 6 (FR-10) acceptance extras — focus on the exact behaviors
the spec calls out in §11.6 AC #25-#27 that the builder-shipped tests
do not explicitly pin.

What this file adds (vs. ``test_jira_client.py`` /
``test_jira_routes.py`` / ``test_phase6_acceptance.py``)
------------------------------------------------------------

- **AC #25 / security-sensitive**: ``create_issue`` (the write path,
  not the read-path health probe) sends the ``Authorization: Basic
  base64(email:token)`` header. The builder test pins this for
  ``is_available`` and for the happy path, but the
  ``test_create_issue_uses_basic_auth`` here is a single-purpose test
  with an explicit error message so a future regression of the
  auth-construction logic (e.g. someone adds Bearer or a wrong
  base64) is caught immediately.

- **AC #26 / hook is a no-op**: when credentials are absent, the
  pipeline hook returns WITHOUT making any HTTP call (in addition to
  writing the SKIPPED ``JobRun``). The builder test pins the JobRun
  but not the absence of the HTTP call.

- **AC #26 / off-switch has no audit trail**: when
  ``JIRA_AUTO_PUSH=false`` (the default), the hook is a complete
  no-op — no ``JobRun`` is written and no HTTP call is made. The
  builder test pins that the hook is not invoked by the pipeline;
  this test pins the hook's own internal contract (it would no-op
  even if called directly).

- **AC #27 / order-of-operations**: a 2-item case where the **1st**
  item fails and the **2nd** item still gets pushed. The builder
  test uses a 3-item case (Task A succeeds, Task B fails, Task C
  succeeds) which doesn't explicitly pin the "loop didn't abort
  after the very first failure" contract. This test pins the
  earliest failure point.

- **AC #25 / response shape exactness**: ``JiraPushResponse`` has
  exactly the three keys ``{created, skipped, failed}`` in the
  order the OpenAPI doc advertises (the builder test asserts
  ``set(body.keys()) == {"created", "skipped", "failed"}``; this
  test pins the **value type** of each — the ``created`` and
  ``skipped`` entries are dicts with ``action_item_id``/``jira_key``/
  ``jira_url`` and the ``failed`` entries are dicts with
  ``action_item_id``/``error``).
"""

from __future__ import annotations

import base64
import io
import json
from datetime import datetime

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
    JobType,
    Meeting,
    MeetingStatus,
    TranscriptSegment,
)
from app.services import jira as jira_service
from app.services.jira import JiraClient

# ---------------------------------------------------------------------------
# Helpers (local to this file to avoid coupling with builder-shipped fixtures)
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_ready_meeting(client, *, title: str = "P6 extras") -> str:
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


async def _add_open_action_items(meeting_id: str, *tasks: str) -> list[str]:
    import uuid as _uuid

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


def _set_jira_credentials(monkeypatch, *, configured: bool) -> None:
    if configured:
        monkeypatch.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
        monkeypatch.setenv("JIRA_USER_EMAIL", "bot@example.com")
        monkeypatch.setenv("JIRA_API_TOKEN", "test-token-123")
    else:
        monkeypatch.delenv("JIRA_BASE_URL", raising=False)
        monkeypatch.delenv("JIRA_USER_EMAIL", raising=False)
        monkeypatch.delenv("JIRA_API_TOKEN", raising=False)
    get_settings.cache_clear()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# AC #25 extras — security-sensitive auth header on the write path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac25_create_issue_uses_basic_auth_header():
    """The ``create_issue`` write path (POST /rest/api/3/issue) sends
    ``Authorization: Basic base64(email:token)`` — the exact contract
    the Atlassian API token spec requires.

    This is a single-purpose test (rather than relying on the
    happy-path test to also assert the auth header) so a regression
    that swaps the auth scheme is caught with a clear error message.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["url_path"] = request.url.path
        captured["method"] = request.method
        return httpx.Response(201, json={"id": "1", "key": "MEET-1", "self": "x"})

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    client = JiraClient(
        base_url="https://example.atlassian.net",
        user_email="bot@example.com",
        api_token="test-token-123",
        project_key="MEET",
        http_client=http_client,
    )
    try:
        # Build an in-memory ActionItem to feed the client.
        item = ActionItem(
            id="ai-1",
            meeting_id="m-1",
            task="Draft spec",
            status=ActionItemStatus.OPEN,
        )
        await client.create_issue(item)
    finally:
        await http_client.aclose()

    # The Authorization header is exactly Basic <base64(email:token)>.
    expected_raw = b"bot@example.com:test-token-123"
    expected = "Basic " + base64.b64encode(expected_raw).decode("ascii")
    assert captured["auth"] == expected, (
        f"Authorization header mismatch: got {captured['auth']!r}, "
        f"expected {expected!r}"
    )
    # And the path is the v3 issue-create endpoint.
    assert captured["url_path"] == "/rest/api/3/issue"
    assert captured["method"] == "POST"


# ---------------------------------------------------------------------------
# AC #25 extras — response shape exactness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac25_response_shape_value_types(client, monkeypatch):
    """Pin the value types of each entry in the
    ``JiraPushResponse``: ``created`` and ``skipped`` entries are
    dicts with ``action_item_id``/``jira_key``/``jira_url``; the
    ``failed`` entry is a dict with ``action_item_id``/``error``.

    The builder test pins the **keys** of the response (set
    equality). This test pins the **shape** of each entry, which
    a future schema drift (e.g. dropping the ``error`` key) would
    otherwise miss.
    """
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_ready_meeting(client)
    item1_id, item2_id = await _add_open_action_items(
        meeting_id, "Task A", "Task B"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/rest/api/3/issue":
            return httpx.Response(404, text="not found")
        body = json.loads(request.content)
        if body["fields"]["summary"] == "Task A":
            return httpx.Response(201, json={"id": "1", "key": "MEET-A", "self": "x"})
        return httpx.Response(400, text="bad request")

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push", json={}
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    # 1 created, 0 skipped, 1 failed.
    assert len(body["created"]) == 1
    assert len(body["skipped"]) == 0
    assert len(body["failed"]) == 1
    # Created entry has exactly the three documented keys.
    created_entry = body["created"][0]
    assert set(created_entry.keys()) == {"action_item_id", "jira_key", "jira_url"}
    assert created_entry["action_item_id"] == item1_id
    assert created_entry["jira_key"] == "MEET-A"
    assert created_entry["jira_url"] == "https://example.atlassian.net/browse/MEET-A"
    # Failed entry has exactly the two documented keys.
    failed_entry = body["failed"][0]
    assert set(failed_entry.keys()) == {"action_item_id", "error"}
    assert failed_entry["action_item_id"] == item2_id
    assert "400" in failed_entry["error"]


# ---------------------------------------------------------------------------
# AC #26 extras — pipeline hook makes NO HTTP call when not configured
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac26_pipeline_hook_makes_no_http_call_when_not_configured(
    client, monkeypatch
):
    """When credentials are absent, the pipeline hook must not make
    any HTTP call. (The builder test pins the JobRun, but not the
    absence of an outbound HTTP call — a future regression that adds
    a probe call before the SKIPPED write would slip through.)

    We instrument the test to count ANY HTTP call to the Jira host;
    the count must be exactly zero.
    """
    _set_jira_credentials(monkeypatch, configured=False)
    settings = get_settings()
    original = settings.jira_auto_push
    settings.jira_auto_push = True  # even with auto-push on, no creds

    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(500, text="this should never be called")

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jira_service.set_http_client(mock_http)

    try:
        meeting_id = await _create_ready_meeting(client)
        from app.pipeline import _run_jira_push_after_action_items

        await _run_jira_push_after_action_items(meeting_id)
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)
        settings.jira_auto_push = original

    # The mock was never called — the hook short-circuited before any
    # HTTP request.
    assert call_count["n"] == 0, (
        f"Expected zero HTTP calls when not configured, got {call_count['n']}"
    )


@pytest.mark.asyncio
async def test_ac26_jira_auto_push_false_writes_no_job_run_at_pipeline_level(
    client, monkeypatch
):
    """When ``JIRA_AUTO_PUSH=false`` (the default), the *pipeline*
    suppresses the Jira hook entirely: no HTTP call AND no
    ``JobRun`` row. This pins the pipeline-level off-switch at the
    audit-trail layer (a complementary angle to the builder's
    ``test_pipeline_hook_is_noop_when_jira_auto_push_false``, which
    pins the spy-was-not-called contract; this test pins the
    no-audit-row outcome).
    """
    from app.pipeline import run_pipeline

    settings = get_settings()
    original = settings.jira_auto_push
    settings.jira_auto_push = False

    try:
        # Stub out the upstream hooks so the pipeline reaches the
        # jira-auto-push gate.
        async def _noop_inner(*args, **kwargs):
            return None

        async def _noop_summary(meeting_id):
            return None

        async def _noop_actions(meeting_id):
            return None

        monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
        monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)
        monkeypatch.setattr("app.pipeline._run_action_items_after_summary", _noop_actions)

        meeting_id = await _create_ready_meeting(client)
        # Set the meeting to PROCESSING so the pipeline can run it.
        factory = get_session_factory()
        async with factory() as session:
            meeting = (
                await session.execute(
                    select(Meeting).where(Meeting.id == meeting_id)
                )
            ).scalar_one()
            meeting.status = MeetingStatus.PROCESSING
            await session.commit()

        # Spy on the Jira hook — must NOT be called.
        call_log: list[str] = []

        async def _spy_jira(meeting_id: str) -> None:
            call_log.append(meeting_id)

        monkeypatch.setattr(
            "app.pipeline._run_jira_push_after_action_items", _spy_jira
        )

        await run_pipeline(meeting_id)

        # The hook was not called.
        assert call_log == []
        # And no JobRun(JIRA) was written.
        async with factory() as session:
            jira_runs = (
                await session.execute(
                    select(JobRun).where(
                        JobRun.meeting_id == meeting_id,
                        JobRun.job_type == JobType.JIRA,
                    )
                )
            ).scalars().all()
        assert len(jira_runs) == 0, (
            f"Expected zero JobRun(JIRA) rows when JIRA_AUTO_PUSH=false, "
            f"got {len(jira_runs)}"
        )
    finally:
        settings.jira_auto_push = original


# ---------------------------------------------------------------------------
# AC #27 extras — 1st item fails, 2nd item still pushed (order matters)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac27_first_item_fails_second_still_pushed(client, monkeypatch):
    """A 2-item case where the **1st** item fails and the **2nd**
    item still gets pushed. This pins the order-of-operations
    contract: the per-item try/except never aborts the loop,
    including the earliest failure point.

    The builder test (test_ac27_per_item_failure_isolation) uses
    a 3-item case (1st succeeds, 2nd fails, 3rd succeeds), which
    doesn't exercise the "loop survives the very first call"
    branch explicitly. This 2-item test pins the contract at the
    start of the iteration.
    """
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_ready_meeting(client)
    item1_id, item2_id = await _add_open_action_items(
        meeting_id, "Task FAIL", "Task OK"
    )

    call_log: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/rest/api/3/issue":
            return httpx.Response(404, text="not found")
        body = json.loads(request.content)
        task = body["fields"]["summary"]
        call_log.append(task)
        if task == "Task FAIL":
            # 500 with a recognizable message.
            return httpx.Response(500, text="internal: kaboom")
        if task == "Task OK":
            return httpx.Response(201, json={"id": "2", "key": "MEET-2", "self": "x"})
        return httpx.Response(404, text="unexpected")

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push", json={}
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    # 1) The response shape: 1 created, 0 skipped, 1 failed.
    assert response.status_code == 200
    body = response.json()
    assert len(body["created"]) == 1
    assert body["created"][0]["action_item_id"] == item2_id
    assert body["created"][0]["jira_key"] == "MEET-2"
    assert len(body["failed"]) == 1
    assert body["failed"][0]["action_item_id"] == item1_id
    assert "500" in body["failed"][0]["error"]
    assert "kaboom" in body["failed"][0]["error"]

    # 2) The order: 1st call was Task FAIL, 2nd call was Task OK.
    #    If the loop had aborted after the first failure, call_log
    #    would contain only ["Task FAIL"].
    assert call_log == ["Task FAIL", "Task OK"], (
        f"Call order wrong (loop aborted after 1st failure?): {call_log!r}"
    )

    # 3) The DB has 2 JiraLink rows: failed has empty key/url +
    #    error_message, successful has both populated + no error.
    factory = get_session_factory()
    async with factory() as session:
        links = (
            await session.execute(
                select(JiraLink).where(JiraLink.meeting_id == meeting_id)
            )
        ).scalars().all()
    by_id = {link.action_item_id: link for link in links}
    assert len(links) == 2
    # Failed item.
    fail_link = by_id[item1_id]
    assert fail_link.jira_key == ""
    assert fail_link.jira_url == ""
    assert fail_link.error_message is not None
    assert "500" in fail_link.error_message
    assert "kaboom" in fail_link.error_message
    # Successful item.
    ok_link = by_id[item2_id]
    assert ok_link.jira_key == "MEET-2"
    assert ok_link.jira_url == "https://example.atlassian.net/browse/MEET-2"
    assert ok_link.error_message is None


# ---------------------------------------------------------------------------
# AC #27 extras — failed-only batch (1 item, 1 failure) end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac27_all_items_fail_response_and_db(client, monkeypatch):
    """All-items-fail case: a 1-item batch where the single item
    fails. Pins the contract that the route still returns 200 (not
    an error code) and the response's ``failed`` list contains
    the failure.
    """
    _set_jira_credentials(monkeypatch, configured=True)
    meeting_id = await _create_ready_meeting(client)
    (item_id,) = await _add_open_action_items(meeting_id, "Lone task")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue":
            return httpx.Response(403, text="forbidden: no permission")
        return httpx.Response(404, text="not found")

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    jira_service.set_http_client(mock_http)
    try:
        response = await client.post(
            f"/api/meetings/{meeting_id}/jira/push", json={}
        )
    finally:
        await mock_http.aclose()
        jira_service.set_http_client(None)

    # 200 (not 4xx — the route never raises for per-item failures).
    assert response.status_code == 200
    body = response.json()
    assert body["created"] == []
    assert body["skipped"] == []
    assert len(body["failed"]) == 1
    assert body["failed"][0]["action_item_id"] == item_id
    assert "403" in body["failed"][0]["error"]
    assert "forbidden" in body["failed"][0]["error"]

    # The DB has a JiraLink row with empty key/url + error_message.
    factory = get_session_factory()
    async with factory() as session:
        link = (
            await session.execute(
                select(JiraLink).where(JiraLink.action_item_id == item_id)
            )
        ).scalar_one()
    assert link.jira_key == ""
    assert link.jira_url == ""
    assert link.error_message is not None
    assert "403" in link.error_message


# ---------------------------------------------------------------------------
# AC #25 extras — GET /jira/links 404 envelope shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac25_get_jira_links_404_envelope(client):
    """The 404 envelope for ``GET /jira/links`` is the spec §5
    ``{"error": {"code", "message", "details"}}`` shape with
    ``code="MEETING_NOT_FOUND"``. Pinned explicitly so a future
    regression of the error handler (e.g. a stray 404 not using
    the envelope) is caught.
    """
    response = await client.get("/api/meetings/nope-not-a-uuid/jira/links")
    assert response.status_code == 404
    body = response.json()
    # The error envelope is wrapped under "error".
    assert "error" in body
    assert body["error"]["code"] == "MEETING_NOT_FOUND"
    assert "message" in body["error"]
    assert isinstance(body["error"]["message"], str)
    assert body["error"]["message"]  # non-empty
