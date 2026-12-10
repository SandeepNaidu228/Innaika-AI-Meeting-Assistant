"""Tests for FR-2: Start/Stop Browser Recording.

Covers POST /api/meetings/recording/start and POST /api/meetings/recording/{id}/stop.
"""

import io

import pytest


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


@pytest.mark.asyncio
async def test_fr2_recording_start(client):
    """Starting a recording returns 201 with meeting_id and started_at."""
    response = await client.post(
        "/api/meetings/recording/start",
        data={"title": "Recorded Meeting"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["meeting_id"]
    assert body["started_at"]


@pytest.mark.asyncio
async def test_fr2_recording_start_missing_title(client):
    """Starting without a title returns 422 (validation error)."""
    response = await client.post("/api/meetings/recording/start")
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_fr2_recording_start_blank_title_accepted(client):
    """Documented behavior: the recording start endpoint accepts a whitespace
    title and stores it as the trimmed value (no min_length check on the
    Form field). This is a minor deviation from the upload endpoint's stricter
    validation; the test pins the actual current behavior so a regression is
    noticed if either side is tightened."""
    response = await client.post(
        "/api/meetings/recording/start",
        data={"title": "   "},
    )
    # Current behavior: whitespace is accepted and stored as "".
    assert response.status_code == 201
    meeting_id = response.json()["meeting_id"]
    get_resp = await client.get(f"/api/meetings/{meeting_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["title"] == ""


@pytest.mark.asyncio
async def test_fr2_recording_stop_success(client):
    """Stopping an in-progress recording returns 200 and persists the file."""
    # Start a recording first.
    start_resp = await client.post(
        "/api/meetings/recording/start",
        data={"title": "Stop test"},
    )
    meeting_id = start_resp.json()["meeting_id"]

    # Stop with a webm blob.
    files = {
        "file": (
            "chunk.webm",
            io.BytesIO(b"\x1a\x45\xdf\xa3" + b"\x00" * 64),
            "audio/webm",
        )
    }
    response = await client.post(
        f"/api/meetings/recording/{meeting_id}/stop", files=files
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meeting_id"] == meeting_id
    assert body["ended_at"]


@pytest.mark.asyncio
async def test_fr2_recording_stop_unknown_meeting(client):
    """Stopping a non-existent meeting returns 404."""
    files = {
        "file": (
            "chunk.webm",
            io.BytesIO(b"\x1a\x45\xdf\xa3" + b"\x00" * 64),
            "audio/webm",
        )
    }
    response = await client.post(
        "/api/meetings/recording/00000000-0000-0000-0000-000000000000/stop",
        files=files,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr2_recording_stop_twice_returns_409(client):
    """Stopping an already-stopped recording returns 409."""
    start_resp = await client.post(
        "/api/meetings/recording/start",
        data={"title": "Double stop"},
    )
    meeting_id = start_resp.json()["meeting_id"]
    files = {
        "file": (
            "chunk.webm",
            io.BytesIO(b"\x1a\x45\xdf\xa3" + b"\x00" * 64),
            "audio/webm",
        )
    }
    first = await client.post(
        f"/api/meetings/recording/{meeting_id}/stop", files=files
    )
    assert first.status_code == 200
    second = await client.post(
        f"/api/meetings/recording/{meeting_id}/stop", files=files
    )
    assert second.status_code == 409


@pytest.mark.asyncio
async def test_fr2_recording_stop_rejects_uploaded_meeting(client):
    """Stopping a meeting that was created via upload (not recording) returns 409."""
    # Create a meeting via upload.
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    upload_resp = await client.post(
        "/api/meetings", files=files, data={"title": "Uploaded"}
    )
    meeting_id = upload_resp.json()["id"]
    stop_files = {
        "file": (
            "chunk.webm",
            io.BytesIO(b"\x1a\x45\xdf\xa3" + b"\x00" * 64),
            "audio/webm",
        )
    }
    response = await client.post(
        f"/api/meetings/recording/{meeting_id}/stop", files=stop_files
    )
    assert response.status_code == 409
