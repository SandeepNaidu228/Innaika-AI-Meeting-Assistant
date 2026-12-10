"""Tests for the rich HTML meeting-email rendering.

- ``render_summary_html`` renders the executive summary + color-coded
  bullet blocks and HTML-escapes content.
- ``render_action_items_table`` renders status badges, owner avatars and
  Jira badges (and a friendly empty state).
- ``render_transcript_html`` renders speaker chips and truncates long
  transcripts.
- ``render_meeting_email`` produces a modern HTML body (hero, section
  cards, CTA) while the plain-text body keeps the stable section layout.
- The full ``send_meeting_summary_email`` hook emits the rich HTML body.
"""

from __future__ import annotations

import io
import json
from datetime import datetime

import pytest

from app.services.emailer import (
    render_action_items_table,
    render_meeting_email,
    render_participants_html,
    render_summary_html,
    render_transcript_html,
)

# ---------------------------------------------------------------------------
# render_summary_html
# ---------------------------------------------------------------------------


def test_summary_html_renders_executive_and_blocks():
    html = render_summary_html(
        {
            "executive_summary": "We decided to ship the v2 API.",
            "key_points": ["Point one", "Point two"],
            "decisions": ["Adopt GraphQL"],
            "risks": ["Migration window is tight"],
            "next_steps": ["Draft the rollout plan"],
        }
    )
    assert "Executive Summary" in html
    assert "We decided to ship the v2 API." in html
    assert "Key Points" in html
    assert "Point one" in html
    assert "Decisions Made" in html
    assert "Risks &amp; Concerns" in html
    assert "Next Steps" in html


def test_summary_html_escapes_content():
    html = render_summary_html(
        {"executive_summary": "<script>alert(1)</script>", "key_points": ["a < b"]}
    )
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_summary_html_empty_fallback():
    assert "No meeting summary available" in render_summary_html(None)
    assert "No meeting summary available" in render_summary_html({})


# ---------------------------------------------------------------------------
# render_action_items_table
# ---------------------------------------------------------------------------


def test_action_items_table_renders_badges_and_avatars():
    html = render_action_items_table(
        [
            {
                "task": "Draft the spec",
                "owner": "Alice Smith",
                "due": "2026-08-20",
                "status": "OPEN",
                "jira": {"key": "MEET-42", "url": "https://jira/x"},
            }
        ]
    )
    assert "Draft the spec" in html
    assert "AS" in html  # avatar initials
    assert "MEET-42" in html
    assert "Open" in html  # status badge (title-cased, CSS uppercases it)
    assert "2026-08-20" in html


def test_action_items_table_empty_friendly_message():
    html = render_action_items_table([])
    assert "No action items" in html


def test_action_items_table_escapes_markup():
    html = render_action_items_table(
        [{"task": "<b>bold</b>", "owner": "A&Co", "due": None, "status": "OPEN"}]
    )
    assert "<b>bold</b>" not in html
    assert "A&amp;Co" in html


# ---------------------------------------------------------------------------
# render_transcript_html
# ---------------------------------------------------------------------------


def test_transcript_html_renders_speaker_chips():
    html = render_transcript_html(
        [
            {"speaker_label": "SPEAKER_00", "text": "Hello everyone"},
            {"speaker_label": "SPEAKER_01", "text": "Thanks, let's start"},
        ]
    )
    assert "SPEAKER_00" in html
    assert "SPEAKER_01" in html
    assert "Hello everyone" in html


def test_transcript_html_truncates_long_transcripts():
    segments = [
        {"speaker_label": "SPEAKER_00", "text": "word " * 6000}  # ~30k chars
    ]
    html = render_transcript_html(segments, max_chars=1000)
    assert "transcript continues" in html


# ---------------------------------------------------------------------------
# render_participants_html
# ---------------------------------------------------------------------------


def test_participants_html_renders_avatars():
    html = render_participants_html([{"name": "Bob Johnson", "email": "bob@example.com"}])
    assert "Bob Johnson" in html
    assert "bob@example.com" in html
    assert "BJ" in html


def test_participants_html_empty_returns_empty_string():
    assert render_participants_html([]) == ""
    assert render_participants_html(None) == ""


# ---------------------------------------------------------------------------
# render_meeting_email
# ---------------------------------------------------------------------------


def test_meeting_email_html_is_rich_and_plain_text_stable():
    text, html = render_meeting_email(
        title="Sprint Review",
        created_at="2026-08-12T10:00:00+00:00",
        duration=3660.0,
        language="en",
        transcript_excerpt="[SPEAKER_00] Ship it.",
        view_url="http://localhost:5173/meetings/abc",
        summary_text="The team agreed to ship.",
        action_items_text="1. Draft spec",
        action_items_html=render_action_items_table([]),
        summary={
            "executive_summary": "The team agreed to ship.",
            "key_points": ["k1"],
            "decisions": [],
            "risks": [],
            "next_steps": [],
        },
        action_items=[
            {
                "task": "Draft the spec",
                "owner": "Alice",
                "due": "2026-08-20",
                "status": "OPEN",
                "jira": None,
            }
        ],
        transcript_segments=[
            {"speaker_label": "SPEAKER_00", "text": "Ship it."}
        ],
        participants=[{"name": "Alice", "email": "alice@example.com"}],
    )
    # Plain text keeps the strings the existing tests rely on.
    assert "The team agreed to ship." in text
    assert "Ship it." in text
    assert "Sprint Review" in text
    # HTML is rich and structured.
    assert "AI Meeting Assistant" in html
    assert "Sprint Review" in html
    assert "Open Full Meeting" in html
    assert "Summary" in html
    assert "Action Items" in html
    assert "Transcript" in html
    assert "Participants" in html
    assert "SPEAKER_00" in html
    assert "Draft the spec" in html
    assert "alice@example.com" in html
    assert "1h 1m" in html  # 3660s duration formatting


# ---------------------------------------------------------------------------
# Full hook integration (rich HTML emitted end-to-end)
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


@pytest.mark.asyncio
async def test_hook_emits_rich_html(client, monkeypatch):
    from sqlalchemy import select

    from app.db import get_session_factory
    from app.models import (
        ActionItem,
        ActionItemStatus,
        Meeting,
        MeetingStatus,
        Participant,
        Summary,
        TranscriptSegment,
    )
    from app.services import meeting_email as meeting_email_module

    files = {"file": ("sample.wav", io.BytesIO(_wav_bytes()), "audio/wav")}
    response = await client.post(
        "/api/meetings", files=files, data={"title": "Rich email test"}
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
        session.add(Participant(meeting_id=meeting_id, name="Alice", email="a@x.com"))
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                start_time=0.0,
                end_time=4.0,
                text="Alice will draft the spec.",
                confidence=0.9,
            )
        )
        session.add(
            Summary(
                id=f"sum-{meeting_id[:8]}",
                meeting_id=meeting_id,
                executive_summary="The team agreed to ship.",
                key_points=json.dumps(["Ship it"]),
                decisions=json.dumps([]),
                risks=json.dumps([]),
                next_steps=json.dumps([]),
                model="gemini",
                generated_at=datetime.utcnow(),
                needs_manual_review=False,
            )
        )
        session.add(
            ActionItem(
                meeting_id=meeting_id,
                task="Draft the rollout plan",
                owner_name_raw="Alice",
                status=ActionItemStatus.OPEN,
                confidence=0.9,
            )
        )
        await session.commit()

    calls: list[dict] = []

    def _fake_send_email(**kwargs):
        calls.append(kwargs)
        return {"status": "sent", "delivered_via": "smtp", "path": ""}

    monkeypatch.setattr(meeting_email_module, "send_email", _fake_send_email)
    result = await meeting_email_module.send_meeting_summary_email(meeting_id)

    assert result["status"] == "sent"
    assert len(calls) == 1
    body_html = calls[0]["body_html"]
    body_text = calls[0]["body_text"]
    # Plain text still carries the transcript line.
    assert "Alice will draft the spec." in body_text
    # Rich HTML carries the new design markers.
    assert "AI Meeting Assistant" in body_html
    assert "Executive Summary" in body_html
    assert "Open Full Meeting" in body_html
    assert "Draft the rollout plan" in body_html
    assert "a@x.com" in body_html
    assert "The team agreed to ship." in body_html


def test_status_badge_variants_render():
    """Sanity: the status pill helper covers the known statuses."""
    from app.services.emailer import _status_badge

    for status in ("OPEN", "IN_PROGRESS", "DONE", "BLOCKED", "weird"):
        html = _status_badge(status)
        assert "border-radius:999px" in html
    assert _status_badge(None) == _status_badge("")
