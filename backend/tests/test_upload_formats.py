"""Tests for the expanded upload format support.

The upload endpoint must accept the common meeting-recording formats
(MP3, WAV, MP4, M4A, WEBM, MOV, MKV, OGG, FLAC, AAC, ...) and reject
unsupported types with the spec-mandated 415 envelope.
"""

from __future__ import annotations

import io

import pytest


def _bytes() -> bytes:
    return b"\x00" * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("meeting.mp3", "audio/mpeg"),
        ("meeting.wav", "audio/wav"),
        ("meeting.mp4", "video/mp4"),
        ("meeting.webm", "video/webm"),
        ("meeting.m4a", "audio/mp4"),
        ("meeting.m4a", "audio/x-m4a"),
        ("meeting.mov", "video/quicktime"),
        ("meeting.m4v", "video/x-m4v"),
        ("meeting.mkv", "video/x-matroska"),
        ("meeting.aac", "audio/aac"),
        ("meeting.ogg", "audio/ogg"),
        ("meeting.opus", "audio/opus"),
        ("meeting.flac", "audio/flac"),
        ("meeting.wma", "audio/x-ms-wma"),
        ("meeting.avi", "video/x-msvideo"),
        ("meeting.mpeg", "video/mpeg"),
        ("meeting.3gp", "video/3gpp"),
    ],
)
async def test_upload_accepts_supported_formats(client, filename, content_type):
    files = {"file": (filename, io.BytesIO(_bytes()), content_type)}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Format test"}
    )
    assert response.status_code == 201, response.text
    assert response.json()["original_filename"] == filename


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("notes.txt", "text/plain"),
        ("meeting.exe", "application/x-msdownload"),
        ("meeting.pdf", "application/pdf"),
        ("meeting.zip", "application/zip"),
    ],
)
async def test_upload_rejects_unsupported_formats(client, filename, content_type):
    files = {"file": (filename, io.BytesIO(_bytes()), content_type)}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Format test"}
    )
    assert response.status_code == 415, response.text
    body = response.json()
    assert body["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
