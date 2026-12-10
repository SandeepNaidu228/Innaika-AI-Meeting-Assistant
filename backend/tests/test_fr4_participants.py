import io

import pytest


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )


async def _create_meeting(client) -> str:
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    data = {"title": "Test"}
    response = await client.post("/api/meetings", files=files, data=data)
    return response.json()["id"]


@pytest.mark.asyncio
async def test_fr4_create_participant(client):
    meeting_id = await _create_meeting(client)
    payload = {"name": "Alice", "email": "alice@example.com", "role": "ATTENDEE"}
    response = await client.post(f"/api/meetings/{meeting_id}/participants", json=payload)
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Alice"
    assert body["email"] == "alice@example.com"


@pytest.mark.asyncio
async def test_fr4_create_participant_with_join_link(client):
    """Optional platform id + join link are stored on create (Phase 8)."""
    meeting_id = await _create_meeting(client)
    payload = {
        "name": "Alice",
        "participant_id": "p-1",
        "participant_link": "https://zoom.us/j/82994031257",
    }
    response = await client.post(
        f"/api/meetings/{meeting_id}/participants", json=payload
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Alice"
    assert body["participant_id"] == "p-1"
    assert body["participant_link"] == "https://zoom.us/j/82994031257"


@pytest.mark.asyncio
async def test_fr4_list_participants(client):
    meeting_id = await _create_meeting(client)
    await client.post(
        f"/api/meetings/{meeting_id}/participants",
        json={"name": "Alice"},
    )
    await client.post(
        f"/api/meetings/{meeting_id}/participants",
        json={"name": "Bob"},
    )
    response = await client.get(f"/api/meetings/{meeting_id}/participants")
    assert response.status_code == 200
    assert len(response.json()) == 2


@pytest.mark.asyncio
async def test_fr4_delete_participant(client):
    meeting_id = await _create_meeting(client)
    create_resp = await client.post(
        f"/api/meetings/{meeting_id}/participants",
        json={"name": "Alice"},
    )
    pid = create_resp.json()["id"]
    response = await client.delete(
        f"/api/meetings/{meeting_id}/participants/{pid}"
    )
    assert response.status_code == 204
    response = await client.get(f"/api/meetings/{meeting_id}/participants")
    assert response.json() == []


@pytest.mark.asyncio
async def test_fr4_delete_missing_participant(client):
    meeting_id = await _create_meeting(client)
    response = await client.delete(
        f"/api/meetings/{meeting_id}/participants/00000000-0000-0000-0000-000000000000"
    )
    assert response.status_code == 404
