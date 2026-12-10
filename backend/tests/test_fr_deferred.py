import io

import httpx
import pytest

from app.services.llm import set_http_client


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


@pytest.fixture
def _mock_ollama_up():
    """Inject a ``MockTransport`` that makes ``/api/tags`` return 200
    (so the chat route's Ollama probe passes). The other Ollama
    endpoints are not exercised because no chunks are available →
    the route returns the spec fallback answer.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        # Serve both the Ollama (/api/tags) and Gemini (/models)
        # availability probes so the chat route passes under either
        # LLM_PROVIDER.
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"models": []})
        return httpx.Response(404, text="not used")

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    set_http_client(client)
    yield
    set_http_client(None)
    # Don't await aclose() — the MockTransport is stateless.


async def _create_meeting(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Deferred"}
    )
    return response.json()["id"]


@pytest.mark.asyncio
async def test_fr8_summary_not_ready(client):
    """FR-8 is no longer deferred (Phase 4). For a meeting that hasn't
    been processed, ``GET /summary`` returns 409 ``MEETING_NOT_READY``."""
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/summary")
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_READY"
    assert body["error"]["details"]["status"] == "UPLOADED"


@pytest.mark.asyncio
async def test_fr9_action_items_not_ready_returns_409(client):
    """FR-9 is no longer deferred (Phase 5). For a meeting that hasn't
    been processed, ``GET /action-items`` returns 409
    ``MEETING_NOT_READY``."""
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/action-items")
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_READY"
    assert body["error"]["details"]["status"] == "UPLOADED"


@pytest.mark.asyncio
async def test_fr9_action_items_post_not_ready_returns_409(client):
    """Complement of the GET test: POST /action-items on a non-READY
    meeting also returns 409 (you cannot create manual items before
    the meeting is ready)."""
    meeting_id = await _create_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Do something"},
    )
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "MEETING_NOT_READY"


@pytest.mark.asyncio
async def test_fr10_jira_deferred(client):
    """FR-10 is no longer deferred (Phase 6). When the Jira
    credentials are absent, ``POST /jira/push`` returns 503
    ``JIRA_NOT_CONFIGURED`` (parity with the other integration
    routes; the spec §11.6 AC #26 contract)."""
    meeting_id = await _create_meeting(client)
    response = await client.post(f"/api/meetings/{meeting_id}/jira/push")
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "JIRA_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_fr13_chat_200_fallback_when_no_chunks(client, _mock_ollama_up):
    """FR-13 is no longer deferred (Phase 7). When Ollama is
    reachable but no chunks are available for the new question, the
    chat route returns 200 with the natural honest fallback answer
    (``"I couldn't find anything about that in this meeting."``)
    and empty citations."""
    response = await client.post(
        "/api/chat",
        json={"question": "What was discussed?"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "OK"
    assert "couldn't find anything about that" in body["answer"]
    assert body["citations"] == []
