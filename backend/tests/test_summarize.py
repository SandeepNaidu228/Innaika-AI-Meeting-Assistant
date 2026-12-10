"""Tests for the LLM summary service (Phase 4: FR-8).

Covers:
- ``build_summary_prompt`` includes the meeting title, date, and the
  speaker-labelled transcript text.
- ``generate_summary`` happy path: valid JSON → Summary row created
  with all 5 fields populated and ``needs_manual_review=False``.
- ``generate_summary`` retry on malformed output (succeeds on the 3rd
  attempt) → Summary row created, JobRun(SUMMARIZE, SUCCESS).
- ``generate_summary`` malformed all retries → Summary row created
  with empty fields, ``needs_manual_review=True``, JobRun SUCCESS.
- ``generate_summary`` Ollama unreachable → ``OllamaUnavailable``
  raised, no Summary row, JobRun(SUMMARIZE, FAILED).
"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.services.llm import OllamaClient, OllamaUnavailable, set_http_client
from app.services.summarize import build_summary_prompt, generate_summary

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_meeting_with_transcript(
    client,
    *,
    title: str = "AC summary test",
    num_segments: int = 3,
) -> str:
    """Create a meeting, mark it READY, and add ``num_segments`` segments."""
    files = {
        "file": (
            "sample.wav",
            io.BytesIO(_wav_bytes()),
            "audio/wav",
        )
    }
    response = await client.post(
        "/api/meetings", files=files, data={"title": title}
    )
    assert response.status_code == 201, response.text
    meeting_id = response.json()["id"]

    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.READY
        meeting.duration_seconds = 120.0
        meeting.language = "en"
        await session.flush()
        for i in range(num_segments):
            session.add(
                TranscriptSegment(
                    meeting_id=meeting_id,
                    speaker_label=f"SPEAKER_{i % 2:02d}",
                    speaker_name=None,
                    start_time=float(i * 5),
                    end_time=float(i * 5 + 4),
                    text=(
                        f"Segment {i}: we discussed the Q3 roadmap and the "
                        f"launch of the new product."
                    ),
                    confidence=0.9,
                )
            )
        await session.commit()
    return meeting_id


def _make_ollama_client(handler) -> OllamaClient:
    """Build an OllamaClient with a MockTransport-injected AsyncClient."""
    transport = httpx.MockTransport(handler)
    return OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="test-model",
        http_client=httpx.AsyncClient(transport=transport),
    )


def _ollama_response(payload: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={"response": json.dumps(payload), "done": True},
    )


# ---------------------------------------------------------------------------
# build_summary_prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_summary_prompt_includes_title_and_segments(client):
    meeting_id = await _create_meeting_with_transcript(client, num_segments=2)
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        segments = (
            await session.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .order_by(TranscriptSegment.start_time)
            )
        ).scalars().all()

    system, user = build_summary_prompt(meeting, list(segments))
    assert "JSON object" in system
    assert "executive_summary" in system
    assert "key_points" in system
    assert "decisions" in system
    assert "risks" in system
    assert "next_steps" in system

    # Meeting metadata in the user prompt.
    assert meeting.title in user
    assert "Duration" in user
    assert "Language" in user
    # Segment text in the user prompt.
    assert "Segment 0" in user
    assert "Segment 1" in user
    # The speaker label prefix must be present.
    assert "SPEAKER_" in user


def test_system_prompt_instructs_detailed_overview():
    """The executive_summary (rendered as the "Overview" section) must be
    coached to produce a reasonably detailed narrative, not a one-liner.
    This pins the prompt guidance that controls Overview verbosity."""
    from app.services.summarize import _SYSTEM_PROMPT

    # Required structural guarantees (still present).
    assert "JSON object" in _SYSTEM_PROMPT
    assert "no markdown" in _SYSTEM_PROMPT.lower()
    for key in ("executive_summary", "key_points", "decisions", "risks", "next_steps"):
        assert key in _SYSTEM_PROMPT

    # New detail guidance for the Overview narrative.
    assert "executive_summary (the meeting Overview)" in _SYSTEM_PROMPT
    assert "2-4 paragraphs" in _SYSTEM_PROMPT
    assert "150-250 words" in _SYSTEM_PROMPT
    assert "what the meeting was mainly about" in _SYSTEM_PROMPT
    assert "major topics discussed" in _SYSTEM_PROMPT
    assert "progress or status" in _SYSTEM_PROMPT
    assert "blockers, or concerns" in _SYSTEM_PROMPT
    assert "decisions or conclusions" in _SYSTEM_PROMPT
    assert "Do NOT invent" in _SYSTEM_PROMPT
    assert "starting every sentence with" in _SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# generate_summary — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_happy_path_creates_row_with_all_fields(client):
    meeting_id = await _create_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "executive_summary": "The team reviewed the Q3 roadmap.",
                "key_points": [
                    "Q3 launch on track",
                    "Hiring freeze in effect",
                ],
                "decisions": ["Ship v2 on 2026-09-15"],
                "risks": ["Dependency on vendor X"],
                "next_steps": ["Send RFC to stakeholders"],
            }
        )

    client_ = _make_ollama_client(handler)
    set_http_client(None)  # ensure no module-level singleton leaks
    summary = await generate_summary(
        meeting_id, max_retries=2, client=client_
    )
    try:
        assert summary.id
        assert summary.meeting_id == meeting_id
        assert summary.executive_summary == (
            "The team reviewed the Q3 roadmap."
        )
        assert json.loads(summary.key_points) == [
            "Q3 launch on track",
            "Hiring freeze in effect",
        ]
        assert json.loads(summary.decisions) == ["Ship v2 on 2026-09-15"]
        assert json.loads(summary.risks) == ["Dependency on vendor X"]
        assert json.loads(summary.next_steps) == ["Send RFC to stakeholders"]
        assert summary.model == "test-model"
        assert summary.generated_at is not None
        assert summary.needs_manual_review is False

        # A SUCCESS JobRun was written.
        factory = get_session_factory()
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(JobRun.meeting_id == meeting_id)
                )
            ).scalars().all()
        s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
        assert len(s_jobs) == 1
        assert s_jobs[0].status == JobStatus.SUCCESS
    finally:
        await client_._http_client.aclose()


# ---------------------------------------------------------------------------
# generate_summary — retry on malformed output
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_retries_on_malformed_output(client):
    """First two attempts return malformed JSON; third returns valid JSON."""
    meeting_id = await _create_meeting_with_transcript(client)

    call_count = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 3:
            # Malformed: a non-JSON string in the response field.
            return httpx.Response(
                200,
                json={"response": "not valid json { ", "done": True},
            )
        return _ollama_response(
            {
                "executive_summary": "Recovered.",
                "key_points": ["k"],
                "decisions": [],
                "risks": [],
                "next_steps": [],
            }
        )

    client_ = _make_ollama_client(handler)
    set_http_client(None)
    summary = await generate_summary(
        meeting_id, max_retries=2, client=client_
    )
    try:
        assert call_count["n"] == 3, (
            f"expected 3 attempts, got {call_count['n']}"
        )
        assert summary.executive_summary == "Recovered."
        assert summary.needs_manual_review is False

        factory = get_session_factory()
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(JobRun.meeting_id == meeting_id)
                )
            ).scalars().all()
        s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
        assert len(s_jobs) == 1
        assert s_jobs[0].status == JobStatus.SUCCESS
    finally:
        await client_._http_client.aclose()


# ---------------------------------------------------------------------------
# generate_summary — all attempts malformed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_all_attempts_malformed_uses_fallback(client):
    """All attempts return malformed JSON → Summary row with empty
    fields and ``needs_manual_review=True``; JobRun is still SUCCESS."""
    meeting_id = await _create_meeting_with_transcript(client)

    call_count = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(
            200, json={"response": "garbage { ", "done": True}
        )

    client_ = _make_ollama_client(handler)
    set_http_client(None)
    summary = await generate_summary(
        meeting_id, max_retries=2, client=client_
    )
    try:
        assert call_count["n"] == 3, (
            f"expected 3 attempts (1 + 2 retries), got {call_count['n']}"
        )
        # Empty fields, but the row exists.
        assert summary.executive_summary in (None, "")
        assert json.loads(summary.key_points or "[]") == []
        assert json.loads(summary.decisions or "[]") == []
        assert json.loads(summary.risks or "[]") == []
        assert json.loads(summary.next_steps or "[]") == []
        assert summary.needs_manual_review is True

        # JobRun is SUCCESS (the row was successfully persisted), but the
        # error_message notes the fallback.
        factory = get_session_factory()
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(JobRun.meeting_id == meeting_id)
                )
            ).scalars().all()
        s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
        assert len(s_jobs) == 1
        assert s_jobs[0].status == JobStatus.SUCCESS
        assert (
            s_jobs[0].error_message is not None
            and "fallback" in s_jobs[0].error_message.lower()
        )
    finally:
        await client_._http_client.aclose()


# ---------------------------------------------------------------------------
# generate_summary — Ollama unreachable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_ollama_unavailable_raises_and_writes_job(client):
    meeting_id = await _create_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client_ = _make_ollama_client(handler)
    set_http_client(None)
    with pytest.raises(OllamaUnavailable):
        await generate_summary(meeting_id, max_retries=2, client=client_)

    try:
        # No Summary row was persisted.
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.execute(
                    select(Summary).where(Summary.meeting_id == meeting_id)
                )
            ).scalars().all()
        assert rows == []

        # A FAILED JobRun was written.
        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(JobRun.meeting_id == meeting_id)
                )
            ).scalars().all()
        s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
        assert len(s_jobs) == 1
        assert s_jobs[0].status == JobStatus.FAILED
        assert "unreachable" in (s_jobs[0].error_message or "").lower()
    finally:
        await client_._http_client.aclose()


@pytest.mark.asyncio
async def test_generate_summary_ollama_500_raises_and_writes_job(client):
    meeting_id = await _create_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    client_ = _make_ollama_client(handler)
    set_http_client(None)
    with pytest.raises(OllamaUnavailable):
        await generate_summary(meeting_id, max_retries=2, client=client_)

    try:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.execute(
                    select(Summary).where(Summary.meeting_id == meeting_id)
                )
            ).scalars().all()
        assert rows == []

        async with factory() as session:
            runs = (
                await session.execute(
                    select(JobRun).where(JobRun.meeting_id == meeting_id)
                )
            ).scalars().all()
        s_jobs = [r for r in runs if r.job_type == JobType.SUMMARIZE]
        assert len(s_jobs) == 1
        assert s_jobs[0].status == JobStatus.FAILED
    finally:
        await client_._http_client.aclose()


# ---------------------------------------------------------------------------
# generate_summary — replaces existing row on regenerate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_replaces_existing_row(client):
    """Regenerate replaces the existing Summary row (no two-row duplicates)."""
    meeting_id = await _create_meeting_with_transcript(client)

    async def first_handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "executive_summary": "First version.",
                "key_points": [],
                "decisions": [],
                "risks": [],
                "next_steps": [],
            }
        )

    client_a = _make_ollama_client(first_handler)
    set_http_client(None)
    first = await generate_summary(meeting_id, max_retries=2, client=client_a)
    await client_a._http_client.aclose()
    first_id = first.id

    async def second_handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "executive_summary": "Second version.",
                "key_points": ["k2"],
                "decisions": [],
                "risks": [],
                "next_steps": [],
            }
        )

    client_b = _make_ollama_client(second_handler)
    second = await generate_summary(meeting_id, max_retries=2, client=client_b)
    await client_b._http_client.aclose()

    assert second.id != first_id
    assert second.executive_summary == "Second version."

    # DB only has the second row.
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].id == second.id


# ---------------------------------------------------------------------------
# generate_summary — error on unknown meeting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_raises_for_unknown_meeting():
    with pytest.raises(ValueError):
        await generate_summary(
            "00000000-0000-0000-0000-000000000000",
            max_retries=0,
        )
