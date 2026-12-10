"""FR-10: Jira Cloud REST API v3 integration (Phase 6).

Public surface
--------------
- :func:`is_configured` — check whether the three required env vars
  (``JIRA_BASE_URL``, ``JIRA_USER_EMAIL``, ``JIRA_API_TOKEN``) are all
  set.
- :class:`JiraClient` — async client that creates issues on a Jira
  Cloud instance. Authenticates with HTTP Basic auth (``email:token``
  base64-encoded), per the Atlassian API token spec.
- :class:`JiraAPIError` — raised on a 4xx/5xx response from the Jira
  REST API. Carries the ``status_code`` and ``response_text`` so the
  caller can record them on a ``JiraLink.error_message`` row.

Authentication
--------------
Jira Cloud uses Basic auth with ``base64(email + ":" + api_token)``
sent in the ``Authorization`` header. We construct the header once per
client (the email/token are read from the settings at construction
time; tests inject a custom client with a different transport).

The module is intentionally small: it does the minimum to make one
``POST /rest/api/3/issue`` call per action item. There is no
``list_issues`` or ``update_issue`` API; Phase 6 only needs the
"create from action item" path.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

import httpx

from app.config import get_settings
from app.models import ActionItem

logger = logging.getLogger("ama.services.jira")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class JiraAPIError(RuntimeError):  # noqa: N818
    """Raised when the Jira REST API returns a 4xx/5xx response.

    Attributes
    ----------
    status_code : int
        The HTTP status code returned by the API.
    response_text : str
        The raw response body (truncated to 1024 chars to keep the
        ``JiraLink.error_message`` column small).
    """

    def __init__(self, status_code: int, response_text: str) -> None:
        self.status_code = status_code
        # Truncate long error bodies so the audit column stays small.
        self.response_text = (response_text or "")[:1024]
        super().__init__(
            f"Jira API error {status_code}: {self.response_text[:200]}"
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _missing_env() -> list[str]:
    settings = get_settings()
    missing: list[str] = []
    if not settings.jira_base_url:
        missing.append("JIRA_BASE_URL")
    if not settings.jira_user_email:
        missing.append("JIRA_USER_EMAIL")
    if not settings.jira_api_token:
        missing.append("JIRA_API_TOKEN")
    return missing


def is_configured() -> bool:
    """True iff all three required env vars are set.

    The settings layer defaults to empty strings, so the check is a
    simple "all non-empty" predicate. Used by the route layer
    (``POST /jira/push``) to return a 503 ``JIRA_NOT_CONFIGURED`` if
    any of the three is missing, and by the pipeline hook to record
    a SKIPPED ``JobRun`` when the auto-push is enabled but the
    credentials are absent.
    """
    return len(_missing_env()) == 0


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def _build_default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))


_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return the module-level singleton ``httpx.AsyncClient`` (tests
    can swap it out via :func:`set_http_client`).
    """
    global _http_client
    if _http_client is None:
        _http_client = _build_default_client()
    return _http_client


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Inject a custom ``httpx.AsyncClient`` (tests). Pass ``None`` to reset."""
    global _http_client
    _http_client = client


async def close_http_client() -> None:
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class JiraClient:
    """Async client for the Jira Cloud REST API v3.

    Parameters
    ----------
    base_url:
        Override the ``JIRA_BASE_URL`` setting (used by tests). The
        trailing slash is stripped.
    user_email:
        Override the ``JIRA_USER_EMAIL`` setting (tests).
    api_token:
        Override the ``JIRA_API_TOKEN`` setting (tests).
    project_key:
        Override the ``JIRA_PROJECT_KEY`` setting (tests). The default
        (``MEET``) is also the spec's documented default.
    http_client:
        Inject a custom ``httpx.AsyncClient`` (tests use this with
        ``httpx.MockTransport``).
    """

    def __init__(
        self,
        base_url: str | None = None,
        user_email: str | None = None,
        api_token: str | None = None,
        project_key: str | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.jira_base_url).rstrip("/")
        self.user_email = user_email if user_email is not None else settings.jira_user_email
        self.api_token = api_token if api_token is not None else settings.jira_api_token
        self.project_key = (
            project_key if project_key is not None else settings.jira_project_key
        )
        self._http_client = http_client

    # ------------------------------------------------------------------
    # Property helpers
    # ------------------------------------------------------------------

    @property
    def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return get_http_client()

    def _auth_header(self) -> str:
        raw = f"{self.user_email}:{self.api_token}".encode()
        encoded = base64.b64encode(raw).decode("ascii")
        return f"Basic {encoded}"

    def _myself_url(self) -> str:
        return f"{self.base_url}/rest/api/3/myself"

    def _issue_url(self) -> str:
        return f"{self.base_url}/rest/api/3/issue"

    # ------------------------------------------------------------------
    # Health probe
    # ------------------------------------------------------------------

    async def is_available(self, *, timeout: float = 2.0) -> bool:
        """Ping ``GET /rest/api/3/myself`` with Basic auth.

        Returns True iff the response is 2xx (i.e. credentials are
        valid AND the Jira instance is reachable). Any other outcome
        (network error, timeout, 4xx, 5xx) → False.

        The 2 s timeout matches the spec's "short timeout so the
        health endpoint stays snappy" requirement (parity with
        ``OllamaClient.is_available``).
        """
        # Validate the instance's own credentials, not the global
        # settings. The constructor accepts overrides so tests can
        # inject custom credentials without touching the env vars.
        if not (self.base_url and self.user_email and self.api_token):
            return False
        try:
            response = await self._client.get(
                self._myself_url(),
                headers={"Authorization": self._auth_header(), "Accept": "application/json"},
                timeout=timeout,
            )
        except httpx.HTTPError:
            return False
        except Exception:  # noqa: BLE001
            return False
        return 200 <= response.status_code < 300

    # ------------------------------------------------------------------
    # Issue creation
    # ------------------------------------------------------------------

    def _build_issue_body(self, action_item: ActionItem) -> dict[str, Any]:
        """Compose the request body for ``POST /rest/api/3/issue``.

        The body uses the Atlassian Document Format for the
        ``description`` field (a paragraph with a single text node).
        The ``duedate`` field is included only when ``action_item.due_date``
        is set, per spec FR-10.
        """
        description_text = action_item.source_text or action_item.task
        fields: dict[str, Any] = {
            "project": {"key": self.project_key},
            "summary": action_item.task,
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": description_text},
                        ],
                    }
                ],
            },
            "issuetype": {"name": "Task"},
        }
        if action_item.due_date is not None:
            # ``ActionItem.due_date`` is stored as a ``datetime``; only
            # the date portion is meaningful for the Jira ``duedate``
            # field. ``datetime.isoformat()`` is the ISO 8601 string
            # the API expects (``YYYY-MM-DD``).
            fields["duedate"] = action_item.due_date.date().isoformat()
        return {"fields": fields}

    async def create_issue(
        self,
        action_item: ActionItem,
        *,
        project_key: str | None = None,
    ) -> tuple[str, str]:
        """Create a Jira issue for the given action item.

        Returns a ``(jira_key, jira_url)`` tuple on a successful 201
        response. The ``jira_url`` is computed as
        ``f"{base_url}/browse/{jira_key}"``.

        Raises
        ------
        JiraAPIError
            On a 4xx or 5xx response. The error carries the
            ``status_code`` and ``response_text`` so the caller can
            record them on a ``JiraLink.error_message`` row.
        """
        # Validate the *instance's* credentials, not the global
        # settings. The constructor accepts overrides so tests can
        # inject custom credentials without touching the env vars.
        if not (self.base_url and self.user_email and self.api_token):
            raise JiraAPIError(
                503,
                "Jira integration is not configured "
                "(missing credentials on the client instance).",
            )

        if project_key is not None:
            self.project_key = project_key

        body = self._build_issue_body(action_item)
        headers = {
            "Authorization": self._auth_header(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(
                self._issue_url(),
                json=body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise JiraAPIError(
                0,
                f"Network error: {exc.__class__.__name__}: {exc}",
            ) from exc

        if response.status_code == 201:
            try:
                payload = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise JiraAPIError(
                    response.status_code,
                    f"201 response was not valid JSON: {exc}",
                ) from exc
            jira_key = payload.get("key")
            if not jira_key:
                raise JiraAPIError(
                    response.status_code,
                    f"201 response missing 'key' field: {payload!r}",
                )
            jira_url = f"{self.base_url}/browse/{jira_key}"
            return (str(jira_key), jira_url)

        # 4xx / 5xx: raise so the caller can record the error_message.
        raise JiraAPIError(response.status_code, response.text or "")
