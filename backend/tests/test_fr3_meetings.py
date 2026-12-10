import io

import pytest


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


async def _create_meeting(client, title="Test") -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    data = {"title": title}
    response = await client.post("/api/meetings", files=files, data=data)
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_fr3_list_meetings(client):
    await _create_meeting(client, title="Alpha")
    await _create_meeting(client, title="Beta")
    response = await client.get("/api/meetings")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] >= 2
    assert len(body["items"]) >= 2


@pytest.mark.asyncio
async def test_fr3_get_meeting(client):
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == meeting_id


@pytest.mark.asyncio
async def test_fr3_get_meeting_404(client):
    response = await client.get("/api/meetings/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr3_list_with_query(client):
    await _create_meeting(client, title="Project Sync")
    await _create_meeting(client, title="Standup")
    response = await client.get("/api/meetings", params={"q": "Project"})
    assert response.status_code == 200
    body = response.json()
    titles = [m["title"] for m in body["items"]]
    assert "Project Sync" in titles


@pytest.mark.asyncio
async def test_fr3_transcript_empty(client):
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/transcript")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_fr3_audio_stream(client):
    meeting_id = await _create_meeting(client)
    response = await client.get(f"/api/meetings/{meeting_id}/audio")
    assert response.status_code == 200
    assert len(response.content) > 0


@pytest.mark.asyncio
async def test_fr3_delete_meeting(client):
    meeting_id = await _create_meeting(client)

    # It exists before deletion.
    get_response = await client.get(f"/api/meetings/{meeting_id}")
    assert get_response.status_code == 200

    delete_response = await client.delete(f"/api/meetings/{meeting_id}")
    assert delete_response.status_code == 200
    assert delete_response.json()["status"] == "deleted"

    # Gone afterwards.
    get_response = await client.get(f"/api/meetings/{meeting_id}")
    assert get_response.status_code == 404
    # The audio endpoint 404s too (meeting is gone from storage).
    audio_response = await client.get(f"/api/meetings/{meeting_id}/audio")
    assert audio_response.status_code == 404


@pytest.mark.asyncio
async def test_fr3_delete_meeting_404(client):
    response = await client.delete(
        "/api/meetings/00000000-0000-0000-0000-000000000000"
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr3_full_reprocess(client):
    """``POST /reprocess?full=true`` wipes derived artifacts, resets the
    meeting to UPLOADED and kicks a from-scratch (non-resume) run."""
    from sqlalchemy import select, update

    from app.db import get_session_factory
    from app.models import Meeting, MeetingStatus, TranscriptSegment

    meeting_id = await _create_meeting(client, title="Full reprocess")

    # Simulate a completed meeting: segments exist and status is READY.

    factory = get_session_factory()
    async with factory() as session:
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=1.0,
                text="hello",
            )
        )
        await session.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .values(status=MeetingStatus.READY)
        )
        await session.commit()

    # Patch the pipeline starter so we can assert the kick args without
    # actually running audio stages in the test.
    kicked: list[tuple[str, bool]] = []

    def _recording_start(mid: str, *, resume: bool = False):
        kicked.append((mid, resume))

    import app.api.routes.meetings as meetings_module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        meetings_module, "start_pipeline_background", _recording_start
    )

    response = await client.post(f"/api/meetings/{meeting_id}/reprocess?full=true")
    monkeypatch.undo()
    assert response.status_code == 202, response.text
    assert kicked == [(meeting_id, False)]

    # Derived artifacts are gone and the meeting is back to UPLOADED.
    from sqlalchemy import func

    async with factory() as session:
        seg_count = (
            await session.execute(
                select(func.count(TranscriptSegment.id)).where(
                    TranscriptSegment.meeting_id == meeting_id
                )
            )
        ).scalar_one()
        status = (
            await session.execute(
                select(Meeting.status).where(Meeting.id == meeting_id)
            )
        ).scalar_one()
    assert seg_count == 0
    assert status == MeetingStatus.UPLOADED
