"""FR-10: Jira service unit tests.

Covers the :class:`JiraClient` + :func:`is_configured` surface in
isolation from the route layer. HTTP calls are mocked with
``httpx.MockTransport``; credentials are injected via env vars and
the per-instance constructor.

Coverage
--------
- ``is_configured()`` returns True when all 3 env vars are set,
  False otherwise.
- ``is_available()`` returns True on a 200 response, False on a
  401/500/network error.
- ``create_issue()`` happy path: mocked 201 response returns
  ``(jira_key, jira_url)``.
- ``create_issue()`` with a 4xx/5xx response raises
  :class:`JiraAPIError` with the right status code.
- ``create_issue()`` includes the right project_key, summary,
  description, issuetype in the request body.
- ``create_issue()`` includes the ``duedate`` field when
  ``action_item.due_date`` is set.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime

import httpx
import pytest

from app.config import get_settings
from app.models import ActionItem, ActionItemStatus
from app.services import jira as jira_service
from app.services.jira import JiraAPIError, JiraClient, is_configured

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _basic_auth_header(email: str, token: str) -> str:
    raw = f"{email}:{token}".encode()
    return f"Basic {base64.b64encode(raw).decode('ascii')}"


def _build_action_item(
    *,
    meeting_id: str = "meeting-1",
    task: str = "Draft the spec.",
    source_text: str | None = "Alice will draft the spec.",
    due_date: datetime | None = None,
) -> ActionItem:
    """Construct an in-memory ``ActionItem`` ORM instance. The
    instance is not persisted; tests use the in-memory attribute
    values only (``JiraClient.create_issue`` only reads attributes).
    """
    return ActionItem(
        id="action-item-1",
        meeting_id=meeting_id,
        task=task,
        owner_id=None,
        owner_name_raw=None,
        due_date=due_date,
        due_date_source=None,
        status=ActionItemStatus.OPEN,
        confidence=None,
        source_text=source_text,
    )


def _make_client(handler) -> tuple[JiraClient, httpx.AsyncClient]:
    """Create a :class:`JiraClient` backed by an ``httpx.MockTransport``."""
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport)
    client = JiraClient(
        base_url="https://example.atlassian.net",
        user_email="bot@example.com",
        api_token="test-token-123",
        project_key="MEET",
        http_client=http_client,
    )
    return client, http_client


# ---------------------------------------------------------------------------
# is_configured
# ---------------------------------------------------------------------------


@pytest.fixture
def _settings_save(monkeypatch):
    """Snapshot the Jira env vars + clear the settings lru_cache."""
    keys = ("JIRA_BASE_URL", "JIRA_USER_EMAIL", "JIRA_API_TOKEN")
    saved = {k: os.environ.get(k) for k in keys}
    # Pin empty strings (not delenv): a present env var beats the
    # `.env` file in pydantic-settings precedence, while deleting the
    # var would fall back to `.env` and leak real credentials.
    for k in keys:
        monkeypatch.setenv(k, "")
    get_settings.cache_clear()  # type: ignore[attr-defined]
    yield monkeypatch
    for k, v in saved.items():
        if v is not None:
            monkeypatch.setenv(k, v)
        else:
            monkeypatch.delenv(k, raising=False)
    get_settings.cache_clear()  # type: ignore[attr-defined]


def test_is_configured_false_when_all_env_vars_missing(_settings_save):
    """All three required env vars missing → ``is_configured`` is False."""
    assert is_configured() is False


def test_is_configured_false_when_only_base_url_set(_settings_save):
    """Only ``JIRA_BASE_URL`` set → still False (need all three)."""
    _settings_save.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
    assert is_configured() is False


def test_is_configured_true_when_all_three_set(_settings_save):
    """All three env vars set → ``is_configured`` is True."""
    _settings_save.setenv("JIRA_BASE_URL", "https://example.atlassian.net")
    _settings_save.setenv("JIRA_USER_EMAIL", "bot@example.com")
    _settings_save.setenv("JIRA_API_TOKEN", "token-123")
    assert is_configured() is True


# Late import: the ``os`` module is used in the fixture above; declare
# it once at module level to keep the fixture clean.
import os  # noqa: E402

# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_available_true_on_200():
    """A 200 from ``GET /rest/api/3/myself`` → ``is_available`` is True."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/api/3/myself"
        return httpx.Response(200, json={"accountId": "abc"})

    client, http_client = _make_client(handler)
    try:
        assert await client.is_available() is True
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_is_available_false_on_401():
    """A 401 (invalid credentials) → ``is_available`` is False."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    client, http_client = _make_client(handler)
    try:
        assert await client.is_available() is False
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_is_available_false_on_500():
    """A 500 → ``is_available`` is False (server-side error)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="oops")

    client, http_client = _make_client(handler)
    try:
        assert await client.is_available() is False
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_is_available_false_on_network_error():
    """A network error (ConnectError) → ``is_available`` is False."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client, http_client = _make_client(handler)
    try:
        assert await client.is_available() is False
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_is_available_uses_basic_auth():
    """The ``Authorization`` header is ``Basic base64(email:token)``."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"accountId": "abc"})

    client, http_client = _make_client(handler)
    try:
        await client.is_available()
    finally:
        await http_client.aclose()

    expected = _basic_auth_header("bot@example.com", "test-token-123")
    assert captured["auth"] == expected


# ---------------------------------------------------------------------------
# create_issue — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_issue_happy_path_returns_key_and_url():
    """A 201 response returns ``(jira_key, jira_url)`` parsed from the
    body. ``jira_url`` is ``{base_url}/browse/{key}``.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            201,
            json={"id": "10000", "key": "MEET-123", "self": "https://example.atlassian.net/rest/api/3/issue/10000"},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item()
        jira_key, jira_url = await client.create_issue(item)
    finally:
        await http_client.aclose()

    assert jira_key == "MEET-123"
    assert jira_url == "https://example.atlassian.net/browse/MEET-123"
    # The auth header was set correctly.
    assert captured["auth"] == _basic_auth_header(
        "bot@example.com", "test-token-123"
    )
    # The URL is the issue-create endpoint.
    assert captured["url"] == "https://example.atlassian.net/rest/api/3/issue"


@pytest.mark.asyncio
async def test_create_issue_request_body_shape():
    """The request body has the spec-mandated shape: project.key,
    summary, description (Atlassian Document Format), issuetype.name,
    and an optional ``duedate`` field.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={"id": "10000", "key": "MEET-1", "self": "https://x/"},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item(
            task="Draft the spec.",
            source_text="Alice will draft the spec.",
        )
        await client.create_issue(item)
    finally:
        await http_client.aclose()

    body = captured["body"]
    assert body["fields"]["project"]["key"] == "MEET"
    assert body["fields"]["summary"] == "Draft the spec."
    assert body["fields"]["issuetype"]["name"] == "Task"
    # Description uses the Atlassian Document Format.
    description = body["fields"]["description"]
    assert description["type"] == "doc"
    assert description["version"] == 1
    assert description["content"][0]["type"] == "paragraph"
    text_node = description["content"][0]["content"][0]
    assert text_node["type"] == "text"
    # The description text falls back to the action item's task when
    # ``source_text`` is the same as ``task`` (or is set explicitly).
    assert text_node["text"] == "Alice will draft the spec."
    # No due date in this test → no ``duedate`` key.
    assert "duedate" not in body["fields"]


@pytest.mark.asyncio
async def test_create_issue_includes_duedate_when_set():
    """When ``action_item.due_date`` is set, the body includes
    ``fields.duedate`` as the ISO date string.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={"id": "10000", "key": "MEET-1", "self": "https://x/"},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item(due_date=datetime(2026, 8, 15, 0, 0, 0))
        await client.create_issue(item)
    finally:
        await http_client.aclose()

    assert captured["body"]["fields"]["duedate"] == "2026-08-15"


@pytest.mark.asyncio
async def test_create_issue_description_falls_back_to_task():
    """When ``source_text`` is None, the description text falls back
    to ``action_item.task`` (per spec: ``action_item.source_text or
    action_item.task``).
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={"id": "10000", "key": "MEET-1", "self": "https://x/"},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item(task="Standalone task.", source_text=None)
        await client.create_issue(item)
    finally:
        await http_client.aclose()

    description = captured["body"]["fields"]["description"]
    text_node = description["content"][0]["content"][0]
    assert text_node["text"] == "Standalone task."


@pytest.mark.asyncio
async def test_create_issue_honors_project_key_override():
    """``create_issue(item, project_key="OTHER")`` overrides the
    constructor's project key in the request body.
    """
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={"id": "10000", "key": "OTHER-9", "self": "https://x/"},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item()
        jira_key, _ = await client.create_issue(item, project_key="OTHER")
    finally:
        await http_client.aclose()

    assert captured["body"]["fields"]["project"]["key"] == "OTHER"
    assert jira_key == "OTHER-9"


# ---------------------------------------------------------------------------
# create_issue — error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_issue_raises_on_4xx():
    """A 400 response raises :class:`JiraAPIError` with the right
    ``status_code`` and ``response_text``.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"errors": {"project": "No permission"}},
        )

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item()
        with pytest.raises(JiraAPIError) as exc_info:
            await client.create_issue(item)
    finally:
        await http_client.aclose()

    err = exc_info.value
    assert err.status_code == 400
    # The response_text is captured (truncated to 1024 chars).
    assert "No permission" in err.response_text


@pytest.mark.asyncio
async def test_create_issue_raises_on_5xx():
    """A 500 response raises :class:`JiraAPIError` with status 500."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item()
        with pytest.raises(JiraAPIError) as exc_info:
            await client.create_issue(item)
    finally:
        await http_client.aclose()

    err = exc_info.value
    assert err.status_code == 500
    assert "internal error" in err.response_text


@pytest.mark.asyncio
async def test_create_issue_raises_on_unauthorized_401():
    """A 401 (invalid credentials) raises :class:`JiraAPIError` with
    status 401 — same shape as 4xx/5xx.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    client, http_client = _make_client(handler)
    try:
        item = _build_action_item()
        with pytest.raises(JiraAPIError) as exc_info:
            await client.create_issue(item)
    finally:
        await http_client.aclose()

    assert exc_info.value.status_code == 401


# ---------------------------------------------------------------------------
# Module-level HTTP client (test injection)
# ---------------------------------------------------------------------------


def test_set_http_client_and_reset():
    """``set_http_client`` injects a client; ``close_http_client`` resets it."""
    sentinel = httpx.AsyncClient()
    jira_service.set_http_client(sentinel)
    try:
        assert jira_service.get_http_client() is sentinel
    finally:
        jira_service.set_http_client(None)
