"""Tests for :mod:`app.services.action_items` (FR-9).

Covers:
- ``build_extraction_prompt`` includes the meeting title, the speaker-
  labelled transcript, and the canonical 4 expected keys.
- ``extract_action_items`` happy path: valid JSON with N items → N
  ``ActionItem`` rows are created.
- The extractor calls :func:`parse_deadline` for each item and
  resolves ``owner_name`` via :func:`resolve_owner`.
- Retry on malformed: 2 malformed + 1 valid = 3 attempts, rows are
  persisted.
- All-malformed fallback: 0 rows, a ``Notification`` is created with
  kind ``ACTION_ITEM_ASSIGNED`` for the meeting's organizer.
- Ollama unavailable: no rows, ``JobRun(EXTRACT_ACTIONS, FAILED)``
  is written and the exception is re-raised.
- Deadline parser confidence < 0.5: ``due_date=NULL`` and
  ``due_date_source="LLM"`` (raw text only).
- Deadline parser confidence >= 0.5: ``due_date`` set,
  ``due_date_source="NL_PARSER"``.
- Owner name matches a user: ``owner_id`` is set, ``owner_name_raw``
  is preserved.
- Owner name has no match: ``owner_id=NULL``, ``owner_name_raw``
  preserved.
"""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    ActionItem,
    DueDateSource,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    Notification,
    NotificationKind,
    NotificationStatus,
    Participant,
    ParticipantRole,
    TranscriptSegment,
    User,
)
from app.services.action_items import (
    build_extraction_prompt,
    extract_action_items,
)
from app.services.llm import OllamaClient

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


async def _create_ready_meeting_with_transcript(
    client,
    *,
    title: str = "AC5 test",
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


def _ollama_response(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"response": json.dumps(payload), "done": True},
    )


def _make_ollama_client(handler) -> OllamaClient:
    transport = httpx.MockTransport(handler)
    return OllamaClient(
        base_url="http://mocked-ollama:11434",
        model="ac5-test",
        http_client=httpx.AsyncClient(transport=transport),
    )


async def _add_user(name: str, email: str) -> User:
    factory = get_session_factory()
    async with factory() as session:
        user = User(name=name, email=email)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _add_organizer(meeting_id: str, email: str) -> None:
    factory = get_session_factory()
    async with factory() as session:
        p = Participant(
            meeting_id=meeting_id,
            name="Organizer",
            email=email,
            role=ParticipantRole.ORGANIZER,
        )
        session.add(p)
        await session.commit()


# ---------------------------------------------------------------------------
# build_extraction_prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_extraction_prompt_includes_title_and_transcript(client):
    meeting_id = await _create_ready_meeting_with_transcript(
        client, num_segments=2
    )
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

    system, user = build_extraction_prompt(meeting, list(segments))
    # System prompt mentions all four expected keys.
    for key in ("task", "owner_name", "due_text", "source_text"):
        assert key in system, f"system prompt missing key: {key}"
    # The user prompt carries the meeting title, the duration, the
    # segment count, and the speaker-labelled transcript.
    assert meeting.title in user
    assert "Duration" in user
    assert "Number of segments" in user
    assert "SPEAKER_" in user
    assert "Segment 0" in user
    assert "Segment 1" in user


# ---------------------------------------------------------------------------
# extract_action_items — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_creates_two_rows(client, monkeypatch):
    """Happy path: valid JSON with 2 items → 2 ActionItem rows."""
    meeting_id = await _create_ready_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Write the Q3 roadmap document.",
                        "owner_name": "Alice",
                        "due_text": "next Friday",
                        "source_text": "Alice will write the roadmap.",
                    },
                    {
                        "task": "Review the design doc.",
                        "owner_name": None,
                        "due_text": None,
                        "source_text": "Someone should review the doc.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(meeting_id, max_retries=2, client=mock_client)
    await mock_client._http_client.aclose()

    assert len(items) == 2
    tasks = sorted(i.task for i in items)
    assert tasks == [
        "Review the design doc.",
        "Write the Q3 roadmap document.",
    ]

    # A SUCCESS JobRun was written.
    factory = get_session_factory()
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    e_jobs = [r for r in runs if r.job_type == JobType.EXTRACT_ACTIONS]
    assert len(e_jobs) == 1
    assert e_jobs[0].status == JobStatus.SUCCESS


# ---------------------------------------------------------------------------
# extract_action_items — calls parse_deadline / resolve_owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_runs_deadline_parser(client, monkeypatch):
    """Spec: the extractor runs the NL deadline parser on ``due_text``."""
    meeting_id = await _create_ready_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Ship the release.",
                        "owner_name": None,
                        "due_text": "2026-08-15",
                        "source_text": "Ship on 2026-08-15.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert len(items) == 1
    assert items[0].due_date is not None
    assert items[0].due_date.year == 2026
    assert items[0].due_date.month == 8
    assert items[0].due_date.day == 15
    assert items[0].due_date_source == DueDateSource.NL_PARSER


@pytest.mark.asyncio
async def test_extract_action_items_runs_owner_resolver(client, monkeypatch):
    """Spec: ``owner_name`` is fuzzy-matched against the ``User`` table."""
    meeting_id = await _create_ready_meeting_with_transcript(client)
    alice = await _add_user("Alice Smith", "alice@example.com")

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Send the report.",
                        "owner_name": "Alice",
                        "due_text": None,
                        "source_text": "Alice will send the report.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert len(items) == 1
    assert items[0].owner_id == alice.id
    # The raw name is preserved for traceability (spec §3.1).
    assert items[0].owner_name_raw == "Alice"


@pytest.mark.asyncio
async def test_extract_action_items_owner_name_no_match_preserves_raw(client):
    """When ``owner_name`` has no user match, ``owner_id=NULL`` and
    ``owner_name_raw`` is preserved."""
    meeting_id = await _create_ready_meeting_with_transcript(client)
    # No users in the table → no match.

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Unknown owner task.",
                        "owner_name": "Some Random Person",
                        "due_text": None,
                        "source_text": "Some Random Person will do X.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert len(items) == 1
    assert items[0].owner_id is None
    assert items[0].owner_name_raw == "Some Random Person"


# ---------------------------------------------------------------------------
# extract_action_items — retry on malformed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_retries_on_malformed_then_succeeds(client):
    """First two attempts return malformed JSON; the third is valid.
    3 total calls; 1 row persisted."""
    meeting_id = await _create_ready_meeting_with_transcript(client)

    call_count = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 3:
            return httpx.Response(
                200,
                json={"response": "garbage not json", "done": True},
            )
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Recovered task.",
                        "owner_name": None,
                        "due_text": None,
                        "source_text": "Recovered.",
                    }
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert call_count["n"] == 3
    assert len(items) == 1
    assert items[0].task == "Recovered task."


# ---------------------------------------------------------------------------
# extract_action_items — all-malformed fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_all_malformed_creates_manual_review_notification(
    client,
):
    """When every attempt is malformed, 0 rows are created and a
    ``Notification(kind=ACTION_ITEM_ASSIGNED)`` is created for the
    meeting's organizer (or the first user with an email)."""
    meeting_id = await _create_ready_meeting_with_transcript(client)
    await _add_organizer(meeting_id, "organizer@example.com")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"response": "still garbage", "done": True}
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert items == []

    # The notification row exists.
    factory = get_session_factory()
    async with factory() as session:
        notifs = (
            await session.execute(
                select(Notification).where(
                    Notification.meeting_id == meeting_id,
                    Notification.kind == NotificationKind.ACTION_ITEM_ASSIGNED,
                )
            )
        ).scalars().all()
    # There may be other ACTION_ITEM_ASSIGNED rows from other tests
    # in the same session — but at least the new manual-review one
    # is present.
    flagged = [
        n
        for n in notifs
        if n.recipient_email == "organizer@example.com"
        and (n.error_message or "").startswith("LLM action item extractor")
    ]
    assert len(flagged) == 1
    assert flagged[0].status == NotificationStatus.QUEUED


# ---------------------------------------------------------------------------
# extract_action_items — Ollama unavailable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_ollama_unavailable_no_rows_failed_job(client):
    """Ollama unreachable → no rows, ``JobRun(EXTRACT_ACTIONS, FAILED)``
    is written, and the exception propagates."""
    from app.services.llm import OllamaUnavailable

    meeting_id = await _create_ready_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    mock_client = _make_ollama_client(handler)
    with pytest.raises(OllamaUnavailable):
        await extract_action_items(
            meeting_id, max_retries=2, client=mock_client
        )
    await mock_client._http_client.aclose()

    # No action items created.
    factory = get_session_factory()
    async with factory() as session:
        items = (
            await session.execute(
                select(ActionItem).where(ActionItem.meeting_id == meeting_id)
            )
        ).scalars().all()
    assert items == []

    # A FAILED JobRun was written.
    async with factory() as session:
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    e_jobs = [r for r in runs if r.job_type == JobType.EXTRACT_ACTIONS]
    assert len(e_jobs) == 1
    assert e_jobs[0].status == JobStatus.FAILED
    assert "LLM unreachable" in (e_jobs[0].error_message or "")


# ---------------------------------------------------------------------------
# extract_action_items — confidence semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_action_items_low_deadline_confidence_falls_back_to_llm(
    client,
):
    """Confidence < 0.5 from the deadline parser → ``due_date=NULL`` and
    ``due_date_source="LLM"`` (raw text only)."""
    meeting_id = await _create_ready_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Do the thing.",
                        "owner_name": None,
                        # Garbage that the parser will not understand.
                        "due_text": "soonish-ish maybe",
                        "source_text": "Soonish.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert len(items) == 1
    assert items[0].due_date is None
    assert items[0].due_date_source == DueDateSource.LLM


@pytest.mark.asyncio
async def test_extract_action_items_high_deadline_confidence_uses_nl_parser(client):
    """Confidence >= 0.5 → ``due_date`` set, ``due_date_source=NL_PARSER``."""
    meeting_id = await _create_ready_meeting_with_transcript(client)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Ship the release.",
                        "owner_name": None,
                        "due_text": "next Friday",
                        "source_text": "Ship next Friday.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    items = await extract_action_items(
        meeting_id, max_retries=2, client=mock_client
    )
    await mock_client._http_client.aclose()

    assert len(items) == 1
    assert items[0].due_date is not None
    assert items[0].due_date_source == DueDateSource.NL_PARSER
