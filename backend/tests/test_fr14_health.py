import io

import pytest


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


@pytest.mark.asyncio
async def test_fr14_health(client):
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert "whisper_available" in body
    assert "diarization_available" in body
    assert "chroma" in body


@pytest.mark.asyncio
async def test_fr14_jobs_list(client):
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Jobs"}
    )
    meeting_id = response.json()["id"]
    jobs_resp = await client.get(f"/api/jobs/{meeting_id}")
    assert jobs_resp.status_code == 200
    assert isinstance(jobs_resp.json(), list)


@pytest.mark.asyncio
async def test_fr14_jobs_missing_meeting(client):
    response = await client.get("/api/jobs/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404
