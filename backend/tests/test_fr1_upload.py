import io

import pytest


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


@pytest.mark.asyncio
async def test_fr1_upload_meeting(client):
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    data = {"title": "Test Meeting"}
    response = await client.post("/api/meetings", files=files, data=data)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["title"] == "Test Meeting"
    assert body["status"] in {"UPLOADED", "PROCESSING", "READY", "FAILED"}
    assert body["id"]


@pytest.mark.asyncio
async def test_fr1_upload_missing_title(client):
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post("/api/meetings", files=files)
    assert response.status_code in (400, 422)


@pytest.mark.asyncio
async def test_fr1_upload_unsupported_type(client):
    files = {
        "file": (
            "sample.txt",
            io.BytesIO(b"hello"),
            "text/plain",
        )
    }
    data = {"title": "Bad type"}
    response = await client.post("/api/meetings", files=files, data=data)
    assert response.status_code == 415


@pytest.mark.asyncio
async def test_fr1_upload_too_large(client, monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "max_upload_mb", 0)

    files = {
        "file": (
            "sample.wav",
            io.BytesIO(b"x" * 10),
            "audio/wav",
        )
    }
    data = {"title": "Too large"}
    response = await client.post("/api/meetings", files=files, data=data)
    assert response.status_code == 413
