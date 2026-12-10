"""Tests for the Microsoft Teams integration HTTP routes (FR-19)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.integrations import teams as teams_service


def _env(monkeypatch, **kwargs):
    # Pin empty strings (not delenv) — see test_integrations_zoom_routes.py.
    for key in (
        "TENANT_ID",
        "TEAMS_CLIENT_ID",
        "TEAMS_CLIENT_SECRET",
    ):
        monkeypatch.setenv(key, "")
    for k, v in kwargs.items():
        monkeypatch.setenv(k, v)
    from app.config import get_settings

    get_settings.cache_clear()  # type: ignore[attr-defined]
    teams_service.reset_token_cache()


def _teams_token(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})


def _teams_list(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "value": [
                {
                    "id": "MSPMEETING-1",
                    "subject": "Sync",
                    "startDateTime": "2026-07-22T10:00:00Z",
                    "endDateTime": "2026-07-22T11:00:00Z",
                }
            ]
        },
    )


# ---------------------------------------------------------------------------
# /status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_status_unconfigured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/teams/status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False
    assert "TENANT_ID" in body["missing"]


@pytest.mark.asyncio
async def test_teams_status_configured(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    response = await client.get("/api/integrations/teams/status")
    assert response.status_code == 200
    assert response.json()["configured"] is True


# ---------------------------------------------------------------------------
# /recordings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_recordings_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.get("/api/integrations/teams/recordings")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TEAMS_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_teams_recordings_returns_list_when_configured(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _teams_token(request)
        if request.url.path.endswith("/me/onlineMeetings"):
            return _teams_list(request)
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        response = await client.get("/api/integrations/teams/recordings")
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert len(body["recordings"]) == 1
    assert body["recordings"][0]["id"] == "MSPMEETING-1"


# ---------------------------------------------------------------------------
# /recordings/{id}/import
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_import_503_when_not_configured(client, monkeypatch):
    _env(monkeypatch)
    response = await client.post(
        "/api/integrations/teams/recordings/MSPMEETING-1/import",
        json={"meeting_title": "Sync"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TEAMS_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_teams_import_201_when_configured(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _teams_token(request)
        if request.url.path.endswith("/me/onlineMeetings/MSPMEETING-1/recordings"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "rec-1",
                            "recordingContentUrl": "https://graph.microsoft.com/dl/rec-1",
                            "contentType": "video/mp4",
                        }
                    ]
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"TEAMS-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        response = await client.post(
            "/api/integrations/teams/recordings/MSPMEETING-1/import",
            json={"meeting_title": "Sync"},
        )
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert response.status_code == 201
    body = response.json()
    assert body["external_source"] == "TEAMS"
    assert body["external_recording_id"] == "MSPMEETING-1"
    assert body["title"] == "Sync"


# ---------------------------------------------------------------------------
# /api/webhooks/teams
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_teams_webhook_handshake_echoes_validation_token(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="csec",
    )
    body = json.dumps({"validationToken": "abc-123"}).encode("utf-8")
    response = await client.post("/api/webhooks/teams", content=body)
    assert response.status_code == 200
    assert response.text == "abc-123"
    assert response.headers["content-type"].startswith("text/plain")


@pytest.mark.asyncio
async def test_teams_webhook_401_when_secret_missing(client, monkeypatch):
    _env(monkeypatch)
    body = json.dumps({"value": []}).encode("utf-8")
    response = await client.post("/api/webhooks/teams", content=body)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


@pytest.mark.asyncio
async def test_teams_webhook_401_when_clientstate_mismatch(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="expected",
    )
    body = json.dumps({"value": [{"clientState": "wrong"}]}).encode("utf-8")
    response = await client.post("/api/webhooks/teams", content=body)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_teams_webhook_200_when_clientstate_matches(client, monkeypatch):
    _env(
        monkeypatch,
        TENANT_ID="t",
        TEAMS_CLIENT_ID="cid",
        TEAMS_CLIENT_SECRET="expected",
    )
    monkeypatch.setenv("DISABLE_AUTOPIPELINE", "true")

    body = json.dumps(
        {
            "value": [
                {
                    "clientState": "expected",
                    "resource": "me/onlineMeetings/MSPMEETING-7/recordings/abc",
                }
            ]
        }
    ).encode("utf-8")

    def router(request: httpx.Request) -> httpx.Response:
        if "oauth2/v2.0/token" in request.url.path:
            return _teams_token(request)
        if request.url.path.endswith(
            "/me/onlineMeetings/MSPMEETING-7/recordings"
        ):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "rec-1",
                            "recordingContentUrl": "https://graph.microsoft.com/dl/rec-1",
                            "contentType": "video/mp4",
                        }
                    ]
                },
            )
        if request.url.path.startswith("/dl/"):
            return httpx.Response(200, content=b"WH-MP4")
        return httpx.Response(404)

    transport = httpx.MockTransport(router)
    mock_client = httpx.AsyncClient(transport=transport)
    teams_service.set_http_client(mock_client)
    try:
        response = await client.post("/api/webhooks/teams", content=body)
    finally:
        await teams_service.close_http_client()
        teams_service.set_http_client(None)

    assert response.status_code == 200
    body_json = response.json()
    assert body_json["status"] == "processed"
    assert len(body_json["imported"]) == 1
    assert body_json["imported"][0]["recording_id"] == "MSPMEETING-7"
