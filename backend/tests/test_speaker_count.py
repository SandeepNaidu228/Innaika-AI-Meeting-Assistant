"""Regression test for the "Total Speakers" count (speaker detection count).

The meeting-detail page renders a "Total Speakers" header. After the
speaker-detection / count fix, that header is derived from the transcript
segments actually shown (distinct ``speaker_label`` values), and the
backend ``GET /speakers`` count must agree with the distinct labels in the
transcript the frontend fetches (``GET /transcript``).

This test pins that invariant:
    speaker_count == len(distinct speaker_label in GET /transcript)

Both endpoints are status-un gated and the suite runs against a temp DB +
temp storage (di ari za tion disabled), so the test never touches real
diarization or an LLM — it is fast and hermetic.
"""

from __future__ import annotations

import io

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import Meeting, TranscriptSegment


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting(client) -> str:
    files = {"file": ("sample.wav", io.BytesIO(_wav_bytes()), "audio/wav")}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Speaker count test"}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_speaker_count_equals_distinct_transcript_labels(client):
    """``speaker_count`` must equal the distinct diarization labels in the
    transcript rows — i.e. never the segment-row count and never stale.

    Mirrors the 5-speaker meeting (SPEAKER_00..04) and confirms the value
    the frontend derives from ``GET /transcript`` matches the value the
    backend reports from ``GET /speakers``.
    """
    meeting_id = await _create_meeting(client)

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        # 5 distinct labels; SPEAKER_00 appears twice (must count once).
        rows = [
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=2.0,
                text="hello",
            ),
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=2.0,
                end_time=4.0,
                text="world",
            ),
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_01",
                start_time=4.0,
                end_time=6.0,
                text="foo",
            ),
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_02",
                start_time=6.0,
                end_time=8.0,
                text="bar",
            ),
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_03",
                start_time=8.0,
                end_time=10.0,
                text="baz",
            ),
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_04",
                start_time=10.0,
                end_time=12.0,
                text="qux",
            ),
        ]
        session.add_all(rows)
        await session.commit()

    # The speakers endpoint is status-un gated and reads segments directly.
    speakers_resp = await client.get(f"/api/meetings/{meeting_id}/speakers")
    assert speakers_resp.status_code == 200, speakers_resp.text
    speakers = speakers_resp.json()
    assert speakers["speaker_count"] == 5, speakers
    assert len(speakers["items"]) == 5
    dup = next(
        i for i in speakers["items"] if i["speaker_label"] == "SPEAKER_00"
    )
    assert dup["segment_count"] == 2  # two rows, one distinct speaker

    # The frontend's data source: GET /transcript returns every segment.
    transcript_resp = await client.get(f"/api/meetings/{meeting_id}/transcript")
    assert transcript_resp.status_code == 200, transcript_resp.text
    labels = {seg["speaker_label"] for seg in transcript_resp.json()}

    # The invariant the meeting-detail header depends on.
    assert speakers["speaker_count"] == len(labels) == 5
