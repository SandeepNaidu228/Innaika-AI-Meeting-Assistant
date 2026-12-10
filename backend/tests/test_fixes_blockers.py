"""Tests for the three BLOCKER fixes from the critic:

- B1: NFR-2 cancel reprocess via `POST /api/meetings/{id}/reprocess?cancel=true`
- B2: FR-3 HTTP Range support on `GET /api/meetings/{id}/audio`
- B3: Error envelope shape `{"error": {"code", "message", "details"}}`
"""
import asyncio
import io

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import Meeting, MeetingStatus
from app.services.job_registry import get_registry


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting(client, title="Fix tests") -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post("/api/meetings", files=files, data={"title": title})
    assert response.status_code == 201, response.text
    return response.json()["id"]


# ---------------------------------------------------------------------------
# B1: NFR-2 cancel reprocess
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b1_cancel_no_running_task_returns_409(client):
    """If no pipeline task is running for the meeting, cancel returns 409."""
    meeting_id = await _create_meeting(client, "No task cancel")
    response = await client.post(f"/api/meetings/{meeting_id}/reprocess?cancel=true")
    assert response.status_code == 409
    body = response.json()
    assert "error" in body
    assert body["error"]["code"] == "NO_RUNNING_JOB"


@pytest.mark.asyncio
async def test_b1_cancel_running_task_marks_meeting_failed(client):
    """If a task is running, cancel returns 200 and marks the meeting FAILED."""
    meeting_id = await _create_meeting(client, "Running task cancel")

    # Inject a fake long-running task into the registry.
    registry = get_registry()
    stop_event = asyncio.Event()

    async def _fake_long_running() -> None:
        try:
            await stop_event.wait()
        except asyncio.CancelledError:
            return

    task = asyncio.create_task(_fake_long_running())
    registry.register(meeting_id, task)

    # The cancel endpoint should cancel the task and mark the meeting FAILED.
    response = await client.post(f"/api/meetings/{meeting_id}/reprocess?cancel=true")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled"
    assert body["meeting_id"] == meeting_id

    # Wait for the task to be cancelled and unregister itself.
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except (asyncio.CancelledError, TimeoutError):
        pass

    # The meeting should now be FAILED with "Cancelled by user".
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert row.status == MeetingStatus.FAILED
        assert row.error_message == "Cancelled by user"

    # The registry should no longer report the task as running.
    assert not registry.is_running(meeting_id)

    stop_event.set()


# ---------------------------------------------------------------------------
# B2: HTTP Range support on /api/meetings/{id}/audio
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b2_audio_range_returns_206(client):
    """GET /api/meetings/{id}/audio with Range header returns 206 + Content-Range."""
    meeting_id = await _create_meeting(client, "Range 206")

    # Get the full file size.
    full = await client.get(f"/api/meetings/{meeting_id}/audio")
    assert full.status_code == 200
    total_size = len(full.content)
    assert total_size > 1024

    # Request first 1024 bytes.
    response = await client.get(
        f"/api/meetings/{meeting_id}/audio",
        headers={"Range": "bytes=0-1023"},
    )
    assert response.status_code == 206, response.text
    assert response.headers["content-range"] == f"bytes 0-1023/{total_size}"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-length"] == "1024"
    assert len(response.content) == 1024
    # First 1024 bytes should match the first 1024 bytes of the full file.
    assert response.content == full.content[:1024]


@pytest.mark.asyncio
async def test_b2_audio_range_mid_range(client):
    """Request a range in the middle of the file."""
    meeting_id = await _create_meeting(client, "Range mid")

    full = await client.get(f"/api/meetings/{meeting_id}/audio")
    total_size = len(full.content)

    # Request bytes 100-199.
    response = await client.get(
        f"/api/meetings/{meeting_id}/audio",
        headers={"Range": "bytes=100-199"},
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 100-199/{total_size}"
    assert response.headers["content-length"] == "100"
    assert response.content == full.content[100:200]


@pytest.mark.asyncio
async def test_b2_audio_range_unsatisfiable_returns_416(client):
    """An out-of-bounds range returns 416 with Content-Range header."""
    meeting_id = await _create_meeting(client, "Range 416")

    full = await client.get(f"/api/meetings/{meeting_id}/audio")
    total_size = len(full.content)

    response = await client.get(
        f"/api/meetings/{meeting_id}/audio",
        headers={"Range": f"bytes={total_size + 100}-{total_size + 200}"},
    )
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{total_size}"


@pytest.mark.asyncio
async def test_b2_audio_no_range_returns_full(client):
    """Without a Range header the full file is returned with Accept-Ranges."""
    meeting_id = await _create_meeting(client, "No range")

    full = await client.get(f"/api/meetings/{meeting_id}/audio")
    assert full.status_code == 200
    assert full.headers["accept-ranges"] == "bytes"
    assert int(full.headers["content-length"]) == len(full.content)


# ---------------------------------------------------------------------------
# B3: Error envelope shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b3_error_envelope_404(client):
    """A 404 returns the spec-mandated envelope `{"error": {"code", "message", "details"}}`."""
    response = await client.get("/api/meetings/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404
    body = response.json()
    assert "error" in body, f"Missing 'error' key in {body}"
    err = body["error"]
    assert "code" in err
    assert "message" in err
    assert "details" in err
    assert err["code"] == "MEETING_NOT_FOUND"


@pytest.mark.asyncio
async def test_b3_error_envelope_415(client):
    """A 415 returns the spec-mandated envelope."""
    files = {
        "file": (
            "bad.txt",
            io.BytesIO(b"hello"),
            "text/plain",
        )
    }
    response = await client.post("/api/meetings", files=files, data={"title": "x"})
    assert response.status_code == 415
    body = response.json()
    assert "error" in body
    assert body["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
    assert "message" in body["error"]
    assert "details" in body["error"]


@pytest.mark.asyncio
async def test_b3_error_envelope_400(client):
    """A 400 (missing title) returns the spec envelope."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post("/api/meetings", files=files, data={"title": "   "})
    assert response.status_code == 400
    body = response.json()
    assert "error" in body
    assert body["error"]["code"] == "MISSING_TITLE"
    assert "message" in body["error"]
    assert "details" in body["error"]
