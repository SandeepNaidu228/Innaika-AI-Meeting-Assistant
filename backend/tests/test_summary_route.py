"""HTTP route tests for the FR-8 Summary endpoints.

Covers:
- ``GET /api/meetings/{id}/summary``
    - 404 when no summary exists yet
    - 200 with the full shape when a summary exists
    - 409 ``MEETING_NOT_READY`` when the meeting is not READY
- ``POST /api/meetings/{id}/summary/regenerate``
    - 200 with a new summary row on the happy path
    - 503 ``OLLAMA_UNAVAILABLE`` when Ollama is unreachable
    - 409 ``MEETING_NOT_READY`` when the meeting is not READY

The Ollama client is patched via the constructor injection helper
(``OllamaClient`` accepts a custom ``http_client``). We monkeypatch
``get_llm_client`` (the provider factory) at the route and service
module level so the test controls both ``is_available()`` and
``generate_json()``.
"""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
)
from app.services.llm import OllamaClient


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_ready_meeting(client) -> str:
    """Create a meeting and mark it READY so the summary endpoints
    accept the meeting as eligible."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "route test"}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        meeting.duration_seconds = 90.0
        meeting.language = "en"
        await session.commit()
    return meeting_id


async def _create_uploaded_meeting(client) -> str:
    """Create a meeting that stays in UPLOADED (default)."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "not ready"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _ollama_response(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"response": json.dumps(payload), "done": True},
    )


def _make_ollama_client(handler) -> OllamaClient:
    transport = httpx.MockTransport(handler)
    return OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="route-test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )


# ---------------------------------------------------------------------------
# GET /api/meetings/{id}/summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_get_404_when_no_summary(client):
    meeting_id = await _create_ready_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/summary")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "SUMMARY_NOT_FOUND"


@pytest.mark.asyncio
async def test_summary_get_200_with_full_shape(client):
    meeting_id = await _create_ready_meeting(client)
    # Seed a Summary row directly.
    factory = get_session_factory()
    async with factory() as session:
        summary = Summary(
            id="fixed-id",
            meeting_id=meeting_id,
            executive_summary="Existing summary.",
            key_points=json.dumps(["p1", "p2"]),
            decisions=json.dumps(["d1"]),
            risks=json.dumps([]),
            next_steps=json.dumps(["n1", "n2"]),
            model="llama3:8b",
            generated_at=None,  # use DB default if any; we set explicitly
            needs_manual_review=False,
        )
        from datetime import datetime

        summary.generated_at = datetime.utcnow()
        session.add(summary)
        await session.commit()

    response = await client.get(f"/api/meetings/{meeting_id}/summary")
    assert response.status_code == 200
    body = response.json()
    assert body["meeting_id"] == meeting_id
    assert body["status"] == "OK"
    assert body["executive_summary"] == "Existing summary."
    assert body["key_points"] == ["p1", "p2"]
    assert body["decisions"] == ["d1"]
    assert body["risks"] == []
    assert body["next_steps"] == ["n1", "n2"]
    assert body["model"] == "llama3:8b"
    assert body["needs_manual_review"] is False
    assert body["generated_at"] is not None


@pytest.mark.asyncio
async def test_summary_get_409_when_meeting_not_ready(client):
    meeting_id = await _create_uploaded_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/summary")
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_READY"
    assert body["error"]["details"]["status"] == "UPLOADED"


@pytest.mark.asyncio
async def test_summary_get_404_for_unknown_meeting(client):
    response = await client.get(
        "/api/meetings/00000000-0000-0000-0000-000000000000/summary"
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "MEETING_NOT_FOUND"


# ---------------------------------------------------------------------------
# POST /api/meetings/{id}/summary/regenerate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_regenerate_happy_path_200(client, monkeypatch):
    meeting_id = await _create_ready_meeting(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "executive_summary": "Brand new summary.",
                "key_points": ["k1"],
                "decisions": [],
                "risks": [],
                "next_steps": [],
            }
        )

    mock_client = _make_ollama_client(handler)

    # Patch the LLM factory used by the route. The route builds a
    # fresh client via get_llm_client() on every request; we replace
    # the factory so the new instance is our mock.
    from app.api.routes import summary as summary_route

    class _PatchedOllamaClient(OllamaClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            # The route calls ``OllamaClient()`` with no model override;
            # we pin the model name to match the test expectation.
            self.model = "route-test-model"
            self._injected = mock_client

        @property
        def _client(self) -> httpx.AsyncClient:
            return mock_client._client

        async def is_available(self, **kwargs):
            return True

        async def generate_json(self, **kwargs):
            return await mock_client.generate_json(**kwargs)

    monkeypatch.setattr(
        summary_route, "get_llm_client", lambda: _PatchedOllamaClient()
    )
    monkeypatch.setattr(
        "app.services.summarize.get_llm_client", lambda: _PatchedOllamaClient()
    )

    response = await client.post(
        f"/api/meetings/{meeting_id}/summary/regenerate"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meeting_id"] == meeting_id
    assert body["executive_summary"] == "Brand new summary."
    assert body["key_points"] == ["k1"]
    assert body["model"] == "route-test-model"
    assert body["needs_manual_review"] is False

    # And the row is persisted.
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].executive_summary == "Brand new summary."


@pytest.mark.asyncio
async def test_summary_regenerate_503_when_ollama_unavailable(client, monkeypatch):
    meeting_id = await _create_ready_meeting(client)

    from app.api.routes import summary as summary_route

    class _DownOllamaClient(OllamaClient):
        async def is_available(self, **kwargs):
            return False

    monkeypatch.setattr(
        summary_route, "get_llm_client", lambda: _DownOllamaClient()
    )

    response = await client.post(
        f"/api/meetings/{meeting_id}/summary/regenerate"
    )
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["error"]["code"] == "OLLAMA_UNAVAILABLE"

    # No Summary row was created.
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_summary_regenerate_409_when_meeting_not_ready(client, monkeypatch):
    meeting_id = await _create_uploaded_meeting(client)

    # Ollama is reachable but the meeting isn't.
    from app.api.routes import summary as summary_route

    class _UpOllamaClient(OllamaClient):
        async def is_available(self, **kwargs):
            return True

    monkeypatch.setattr(
        summary_route, "get_llm_client", lambda: _UpOllamaClient()
    )

    response = await client.post(
        f"/api/meetings/{meeting_id}/summary/regenerate"
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MEETING_NOT_READY"


@pytest.mark.asyncio
async def test_summary_regenerate_404_for_unknown_meeting(client, monkeypatch):
    from app.api.routes import summary as summary_route

    class _UpOllamaClient(OllamaClient):
        async def is_available(self, **kwargs):
            return True

    monkeypatch.setattr(
        summary_route, "get_llm_client", lambda: _UpOllamaClient()
    )

    response = await client.post(
        "/api/meetings/00000000-0000-0000-0000-000000000000/summary/regenerate"
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_summary_regenerate_creates_job_run(client, monkeypatch):
    """A successful regenerate records a ``JobRun(SUMMARIZE, SUCCESS)``."""
    meeting_id = await _create_ready_meeting(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "executive_summary": "OK",
                "key_points": [],
                "decisions": [],
                "risks": [],
                "next_steps": [],
            }
        )

    mock_client = _make_ollama_client(handler)

    from app.api.routes import summary as summary_route

    class _PatchedOllamaClient(OllamaClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.model = "route-test-model"

        @property
        def _client(self):
            return mock_client._client

        async def is_available(self, **kwargs):
            return True

        async def generate_json(self, **kwargs):
            return await mock_client.generate_json(**kwargs)

    monkeypatch.setattr(
        summary_route, "get_llm_client", lambda: _PatchedOllamaClient()
    )
    monkeypatch.setattr(
        "app.services.summarize.get_llm_client", lambda: _PatchedOllamaClient()
    )

    response = await client.post(
        f"/api/meetings/{meeting_id}/summary/regenerate"
    )
    assert response.status_code == 200

    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
    assert len(s_jobs) >= 1
    assert all(j.status == JobStatus.SUCCESS for j in s_jobs)
