"""Tests for FR-7: Edit Transcript.

Covers PATCH /api/meetings/{id}/segments/{segment_id} with 200, 404, 400 paths.
"""

import io

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import Meeting, MeetingStatus, TranscriptSegment


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


async def _create_meeting_with_segment(client, text="hello world") -> tuple[str, str]:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    resp = await client.post("/api/meetings", files=files, data={"title": "Edit me"})
    meeting_id = resp.json()["id"]

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        seg = TranscriptSegment(
            meeting_id=meeting_id,
            speaker_label="SPEAKER_00",
            start_time=0.0,
            end_time=1.0,
            text=text,
        )
        session.add(seg)
        await session.commit()
        await session.refresh(seg)
        return meeting_id, seg.id


@pytest.mark.asyncio
async def test_fr7_update_segment_text(client):
    meeting_id, seg_id = await _create_meeting_with_segment(client, "original")
    response = await client.patch(
        f"/api/meetings/{meeting_id}/segments/{seg_id}",
        json={"text": "edited text"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] == "edited text"


@pytest.mark.asyncio
async def test_fr7_update_segment_speaker_label(client):
    meeting_id, seg_id = await _create_meeting_with_segment(client)
    response = await client.patch(
        f"/api/meetings/{meeting_id}/segments/{seg_id}",
        json={"speaker_label": "SPEAKER_01"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["speaker_label"] == "SPEAKER_01"


@pytest.mark.asyncio
async def test_fr7_update_segment_not_found(client):
    meeting_id, _ = await _create_meeting_with_segment(client)
    response = await client.patch(
        f"/api/meetings/{meeting_id}/segments/00000000-0000-0000-0000-000000000000",
        json={"text": "nope"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr7_update_segment_meeting_not_ready(client):
    """Updating a segment on a non-READY meeting returns 400."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    resp = await client.post("/api/meetings", files=files, data={"title": "Not ready"})
    meeting_id = resp.json()["id"]

    # Insert a segment directly while the meeting is in UPLOADED state.
    factory = get_session_factory()
    async with factory() as session:
        seg = TranscriptSegment(
            meeting_id=meeting_id,
            speaker_label="SPEAKER_00",
            start_time=0.0,
            end_time=1.0,
            text="hello",
        )
        session.add(seg)
        await session.commit()
        await session.refresh(seg)
        seg_id = seg.id

    response = await client.patch(
        f"/api/meetings/{meeting_id}/segments/{seg_id}",
        json={"text": "try to edit"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_fr7_update_segment_meeting_not_found(client):
    response = await client.patch(
        "/api/meetings/00000000-0000-0000-0000-000000000000/segments/00000000-0000-0000-0000-000000000000",
        json={"text": "x"},
    )
    assert response.status_code == 404
