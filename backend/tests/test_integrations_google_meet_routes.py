"""Tests for the Google Meet integration HTTP routes (FR-20)."""

from __future__ import annotations

import httpx
import pytest

from app.services.integrations import google_meet as google_service


def _env(monkeypatch, **kwargs):
    # Pin empty strings (not delenv) — see test_integrations_zoom_routes.py.
    for key in (
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    from app.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    google_service.reset_token_cache()


def _google_token(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})


def _drive_list(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "files": [
                {
                    "id": "file-1",
                    "name": "Meet recording 1",
                    "createdTime": "2026-07-22T10:00:00Z",
                    "mimeType": "video/mp4",
                    "webContentLink": "https://drive.google.com/dl/file-1",
                }
            ]
        },
    )


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_meet_status_unconfigured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/google_meet/status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False
    assert any(
        m.startswith("GOOGLE_") for m in body["missing"]
    )


@pytest.mark.asyncio
async def test_google_meet_status_configured(client, monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    response = await client.get("/api/integrations/google_meet/status")
    assert response.status_code == 200
    assert response.json()["configured"] is True


# ---------------------------------------------------------------------------
# /recordings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_meet_recordings_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/google_meet/recordings")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "GOOGLE_MEET_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_google_meet_recordings_returns_list_when_configured(
    client, monkeypatch
):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _google_token(request)
        if request.url.path.endswith("/drive/v3/files"):
            return _drive_list(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        response = await client.get("/api/integrations/google_meet/recordings")
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert len(body["recordings"]) == 1
    assert body["recordings"][0]["id"] == "file-1"


# ---------------------------------------------------------------------------
# /recordings/{id}/import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_meet_import_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.post(
        "/api/integrations/google_meet/recordings/file-1/import",
        json={"meeting_title": "Demo"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "GOOGLE_MEET_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_google_meet_import_201_when_configured(client, monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token" and "oauth2.googleapis.com" in str(request.url):
            return _google_token(request)
        if request.url.path.endswith("/drive/v3/files/file-1") and "alt=media" not in str(request.url):
            return httpx.Response(
                200,
                json={
                    "id": "file-1",
                    "name": "file-1.mp4",
                    "mimeType": "video/mp4",
                    "webContentLink": "https://drive.google.com/dl/file-1",
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"GOOGLE-MP4")
        if request.url.path.endswith("/drive/v3/files/file-1"):
            return httpx.Response(200, content=b"GOOGLE-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    google_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/google_meet/recordings/file-1/import",
            json={"meeting_title": "Demo"},
        )
    finally:
        await google_service.close_http_client()
        google_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "GOOGLE_MEET"
    assert body["external_recording_id"] == "file-1"
    assert body["title"] == "Demo"


# ---------------------------------------------------------------------------
# /api/webhooks/google_meet
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_meet_webhook_401_when_secret_missing(client, monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
        # no GOOGLE_WEBHOOK_SECRET
    )
    response = await client.post(
        "/api/webhooks/google_meet",
        content=b"",
        headers={"X-Goog-Channel-Token": "anything"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


@pytest.mark.asyncio
async def test_google_meet_webhook_200_when_token_matches(client, monkeypatch):
    _env(
        monkeypatch,
        GOOGLE_OAUTH_REFRESH_TOKEN="rtok",
        GOOGLE_CLIENT_ID="cid",
        GOOGLE_CLIENT_SECRET="csec",
        GOOGLE_WEBHOOK_SECRET="googsecret",
    )
    response = await client.post(
        "/api/webhooks/google_meet",
        content=b"",
        headers={
            "X-Goog-Channel-Token": "googsecret",
            "X-Goog-Channel-ID": "channel-42",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "acknowledged"
    assert body["channel_id"] == "channel-42"
