"""Tests for the Zoom integration HTTP routes (FR-18)."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from app.services.integrations import zoom as zoom_service


def _env(monkeypatch, **kwargs):
    # Pin empty strings (not delenv): a present env var beats the
    # `.env` file in pydantic-settings precedence, while deleting the
    # var would fall back to `.env` and leak real credentials.
    for key in (
        "ZOOM_ACCOUNT_ID",
        "ZOOM_CLIENT_ID",
        "ZOOM_CLIENT_SECRET",
        "ZOOM_WEBHOOK_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    from app.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    zoom_service.reset_token_cache()


def _zoom_oauth_mock(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})


def _zoom_list(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "meetings": [
                {
                    "uuid": "rec-1",
                    "topic": "Demo",
                    "recording_files": [
                        {
                            "file_type": "MP4",
                            "download_url": "https://zoom.us/dl/rec-1.mp4",
                        }
                    ],
                }
            ]
        },
    )


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zoom_status_returns_unconfigured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/zoom/status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False
    assert "ZOOM_CLIENT_ID" in body["missing"]


@pytest.mark.asyncio
async def test_zoom_status_returns_configured(client, monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    response = await client.get("/api/integrations/zoom/status")
    assert response.status_code == 200
    assert response.json()["configured"] is True
    assert response.json()["missing"] == []


# ---------------------------------------------------------------------------
# /recordings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zoom_recordings_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/zoom/recordings")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "ZOOM_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_zoom_recordings_returns_list_when_configured(client, monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock(request)
        if request.url.path.endswith("/users/me/recordings"):
            return _zoom_list(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        response = await client.get("/api/integrations/zoom/recordings")
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert len(body["recordings"]) == 1
    assert body["recordings"][0]["id"] == "rec-1"


# ---------------------------------------------------------------------------
# /recordings/{id}/import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zoom_import_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.post(
        "/api/integrations/zoom/recordings/rec-1/import",
        json={"meeting_title": "Demo"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ZOOM_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_zoom_import_201_when_configured(client, monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock(request)
        if request.url.path.endswith("/meetings/rec-1/recordings"):
            return httpx.Response(
                200,
                json={
                    "recording_files": [
                        {
                            "file_type": "MP4",
                            "download_url": "https://zoom.us/dl/rec-1.mp4",
                        }
                    ]
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"FAKE-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/zoom/recordings/rec-1/import",
            json={"meeting_title": "Demo"},
        )
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "ZOOM"
    assert body["external_recording_id"] == "rec-1"
    assert body["title"] == "Demo"


# ---------------------------------------------------------------------------
# /api/webhooks/zoom
# ---------------------------------------------------------------------------


def _sign(body: bytes, ts: str, secret: str) -> str:
    msg = f"v0:{ts}:{body.decode('utf-8')}"
    return "v0=" + hmac.new(
        secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
    ).hexdigest()


@pytest.mark.asyncio
async def test_zoom_webhook_401_when_secret_missing(client, monkeypatch):
    _env(monkeypatch)
    response = await client.post(
        "/api/webhooks/zoom",
        content=b"{}",
        headers={
            "x-zm-signature": "v0=anything",
            "x-zm-request-timestamp": "1700000000",
        },
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


@pytest.mark.asyncio
async def test_zoom_webhook_401_when_signature_invalid(client, monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
        ZOOM_WEBHOOK_SECRET="secret",
    )
    response = await client.post(
        "/api/webhooks/zoom",
        content=b"{}",
        headers={
            "x-zm-signature": "v0=deadbeef",
            "x-zm-request-timestamp": "1700000000",
        },
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_zoom_webhook_200_when_signature_valid(client, monkeypatch):
    _env(
        monkeypatch,
        ZOOM_ACCOUNT_ID="acct",
        ZOOM_CLIENT_ID="cid",
        ZOOM_CLIENT_SECRET="csec",
        ZOOM_WEBHOOK_SECRET="secret",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    body = json.dumps(
        {
            "event": "recording.completed",
            "payload": {
                "object": {
                    "id": "rec-hook-1",
                    "uuid": "rec-hook-1",
                    "topic": "Hooked",
                }
            },
        }
    ).encode("utf-8")
    ts = "1700000000"
    sig = _sign(body, ts, "secret")

    def router(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/token"):
            return _zoom_oauth_mock(request)
        if request.url.path.endswith("/meetings/rec-hook-1/recordings"):
            return httpx.Response(
                200,
                json={
                    "recording_files": [
                        {
                            "file_type": "MP4",
                            "download_url": "https://zoom.us/dl/rec-hook-1.mp4",
                        }
                    ]
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"HOOK")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    zoom_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/webhooks/zoom",
            content=body,
            headers={
                "x-zm-signature": sig,
                "x-zm-request-timestamp": ts,
            },
        )
    finally:
        await zoom_service.close_http_client()
        zoom_service.set_http_client(None)

    assert response.status_code == 200
    body_json = response.json()
    assert body_json["status"] == "imported"
    assert body_json["recording_id"] == "rec-hook-1"
