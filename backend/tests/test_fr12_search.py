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


async def _seed_meeting(client, title, segments_text):
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post("/api/meetings", files=files, data={"title": title})
    meeting_id = response.json()["id"]

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        await session.commit()
        for i, text in enumerate(segments_text):
            seg = TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=float(i),
                end_time=float(i + 1),
                text=text,
            )
            session.add(seg)
        await session.commit()
    return meeting_id


@pytest.mark.asyncio
async def test_fr12_search_by_text(client):
    await _seed_meeting(
        client,
        "Quarterly Review",
        ["Discussed the roadmap", "Talked about hiring", "Budget concerns"],
    )
    await _seed_meeting(
        client,
        "Standup",
        ["Yesterday: shipped feature", "Today: code review", "Blockers: none"],
    )
    response = await client.get("/api/search", params={"q": "roadmap"})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "roadmap"
    assert body["total_meetings"] >= 1
    titles = [m["meeting"]["title"] for m in body["meetings"]]
    assert "Quarterly Review" in titles


@pytest.mark.asyncio
async def test_fr12_search_by_title(client):
    await _seed_meeting(client, "Engineering Sync", ["nothing relevant"])
    response = await client.get("/api/search", params={"q": "Engineering"})
    assert response.status_code == 200
    body = response.json()
    titles = [m["meeting"]["title"] for m in body["meetings"]]
    assert "Engineering Sync" in titles


@pytest.mark.asyncio
async def test_fr12_search_empty_query(client):
    """An empty ``q`` returns 400 ``EMPTY_QUERY`` (Phase 7 spec
    contract)."""
    response = await client.get("/api/search", params={"q": ""})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "EMPTY_QUERY"
