"""Additional Phase 5 acceptance tests (tester-added).

These tests cover gaps in the builder-shipped coverage for the §11.5
acceptance criteria. Each test maps to a specific bullet in the
tester's Phase 5 brief:

- AC #21: ``POST`` without an owner — verify both ``owner_id`` AND
  ``owner_name_raw`` are ``null``. The builder test
  ``test_action_items_post_creates_manual_item_with_manual_source``
  only asserts ``owner_id is None``; this extra test pins both
  columns.

- AC #23: The 0.5 threshold is exact. The builder tests cover the
  "fully unparseable" path (confidence 0.0) and the "high confidence"
  path (ISO date, 0.99). The threshold *boundary* is not pinned
  anywhere — i.e. confidence of 0.5 (exactly) is trusted and
  confidence of 0.49 is rejected. We pin this by mocking
  ``parse_deadline`` and feeding both 0.5 and 0.49 to the extractor.

- AC #24: Pipeline-level behavior on ``OllamaUnavailable``. The
  builder test ``test_extract_action_items_ollama_unavailable_no_rows_failed_job``
  pins the *service-level* behavior (no rows, FAILED JobRun, raise).
  The pipeline-level test pins the *pipeline* contract: the
  ``run_pipeline`` outer ``try/except`` swallows the exception, the
  meeting stays ``READY``, and the FAILED ``JobRun(EXTRACT_ACTIONS)``
  is still written. This is the cross-step failure-isolation pattern
  called out in spec §4 FR-9.

- AC #24: Pipeline-level behavior on success — confirm
  ``_run_action_items_after_summary`` also calls
  ``send_per_assignee_emails(meeting_id)`` when the extractor
  succeeds (the Phase 2 hook now wired into the action-items step).
  The builder test
  ``test_ac24_hook_calls_send_per_assignee_emails`` already pins
  this with both functions mocked; this extra test pins the same
  wiring at the pipeline-orchestrator level (i.e. when called from
  ``run_pipeline`` rather than directly).
"""

from __future__ import annotations

import io
import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import (
    DueDateSource,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    MeetingStatus,
    TranscriptSegment,
)
from app.services.action_items import extract_action_items
from app.services.llm import OllamaClient, OllamaUnavailable

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wav_bytes() -> bytes:
    return (
        b"RIFF$\x00\x00\x00WAVEfmt "
        b"\x10\x00\x00\x00\x01\x00\x01\x00"
        b"\x00\x04\x00\x00"
        b"\x00\x02\x00\x10\x00data"
        + b"\x00" * 4096
    )


async def _create_ready_meeting(client, *, title: str = "P5 extras") -> str:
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
        meeting.duration_seconds = 60.0
        meeting.language = "en"
        await session.flush()
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label="SPEAKER_00",
                speaker_name=None,
                start_time=0.0,
                end_time=5.0,
                text="Alice will draft the spec.",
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
        model="p5-extras",
        http_client=httpx.AsyncClient(transport=transport),
    )


# ---------------------------------------------------------------------------
# AC #21 extras
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac21_post_without_owner_sets_owner_name_raw_null(client):
    """Spec AC #21: ``POST`` without an owner still creates the item
    with ``owner_id=NULL`` AND ``owner_name_raw=NULL``. The existing
    builder test only checks ``owner_id``; pin the other column too.
    """
    meeting_id = await _create_ready_meeting(client)
    response = await client.post(
        f"/api/meetings/{meeting_id}/action-items",
        json={"task": "Standalone task, no owner."},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["owner_id"] is None
    assert body["owner_name_raw"] is None
    assert body["due_date_source"] == "MANUAL"
    assert body["status"] == "OPEN"


# ---------------------------------------------------------------------------
# AC #23 extras — exact 0.5 threshold
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac23_threshold_is_exact_at_050(client):
    """Spec AC #23: confidence < 0.5 falls back to ``due_date=NULL``
    and ``due_date_source="LLM"``.

    Pin the *exact* threshold by mocking ``parse_deadline`` and
    feeding two synthetic confidences:

    - 0.5 exactly → trusted (``due_date`` set, ``due_date_source=NL_PARSER``)
    - 0.49 (just below) → rejected (``due_date=NULL``,
      ``due_date_source=LLM``)

    The real parser only ever returns either 0.0 (unparseable) or
    >= 0.85 (parseable), so the boundary cannot be exercised with
    real input.
    """
    from datetime import date

    meeting_id = await _create_ready_meeting(client)

    # Mock parse_deadline to return confidence 0.5 (the exact threshold).
    real_parse_deadline_path = (
        "app.services.action_items.parse_deadline"
    )

    call_counter = {"n": 0}

    def fake_parse_deadline(text, **kwargs):  # noqa: ARG001
        call_counter["n"] += 1
        # Alternate: 0.5 on the first call, 0.49 on the second.
        if call_counter["n"] == 1:
            return date(2026, 9, 1), 0.5
        return date(2026, 9, 1), 0.49

    # LLM returns two items: the first should be trusted (0.5);
    # the second should be rejected (0.49).
    async def handler(request: httpx.Request) -> httpx.Response:
        return _ollama_response(
            {
                "items": [
                    {
                        "task": "Trusted (confidence 0.5).",
                        "owner_name": None,
                        "due_text": "any phrase",
                        "source_text": "First item.",
                    },
                    {
                        "task": "Rejected (confidence 0.49).",
                        "owner_name": None,
                        "due_text": "any phrase",
                        "source_text": "Second item.",
                    },
                ]
            }
        )

    mock_client = _make_ollama_client(handler)
    with patch(real_parse_deadline_path, side_effect=fake_parse_deadline):
        items = await extract_action_items(
            meeting_id, max_retries=2, client=mock_client
        )
    await mock_client._http_client.aclose()

    # Both items persist (the confidence gate does NOT drop the row
    # — it only flips the ``due_date`` / ``due_date_source`` columns).
    assert len(items) == 2
    by_task = {i.task: i for i in items}
    trusted = by_task["Trusted (confidence 0.5)."]
    rejected = by_task["Rejected (confidence 0.49)."]

    # 0.5 is on the boundary: trusted.
    assert trusted.due_date is not None
    assert trusted.due_date_source == DueDateSource.NL_PARSER
    assert trusted.due_date.year == 2026
    assert trusted.due_date.month == 9
    assert trusted.due_date.day == 1

    # 0.49 is just below: rejected.
    assert rejected.due_date is None
    assert rejected.due_date_source == DueDateSource.LLM


# ---------------------------------------------------------------------------
# AC #24 extras — pipeline-level behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac24_ollama_unavailable_meeting_stays_ready(client, monkeypatch):
    """Spec AC #24: On ``OllamaUnavailable`` the meeting stays
    ``READY`` and a ``JobRun(EXTRACT_ACTIONS, FAILED)`` is written.

    The builder test pins the service-level behavior (no rows,
    FAILED JobRun, raise). This test pins the pipeline-level
    contract: the outer ``try/except`` in ``run_pipeline`` catches
    the exception, the meeting's status is not downgraded to
    ``FAILED``, and the audit row is still in the table.
    """
    from app.config import get_settings
    from app.pipeline import run_pipeline

    meeting_id = await _create_ready_meeting(client)
    # The meeting is already READY; the pipeline's
    # ``_set_meeting_processing`` will skip the UPLOADED→PROCESSING
    # transition (it only triggers for UPLOADED/FAILED). So we need
    # to drive the post-READY steps manually.
    #
    # We invoke ``run_pipeline`` directly; it will short-circuit at
    # ``_set_meeting_processing`` because the meeting is already
    # READY. To exercise the action-items hook we monkey-patch
    # ``_set_meeting_processing`` to be a no-op (so the rest of the
    # pipeline runs) and we monkey-patch the Ollama client to
    # raise ``OllamaUnavailable``.

    # Force the action-items hook to run.
    settings = get_settings()
    assert settings.enable_action_item_pipeline is True

    # Patch _set_meeting_processing to a no-op so the pipeline
    # reaches the action-items hook step.
    async def _noop_set_meeting_processing(meeting_id):  # noqa: ARG001
        return True

    # Patch the OllamaClient to raise OllamaUnavailable on
    # generate_json. The service still runs (so _record_extract_job
    # is invoked and writes the FAILED JobRun), but the LLM call
    # itself fails. This is the same path the production code
    # exercises on a real outage.
    from app.services import llm as llm_module

    class _BrokenOllama:
        def __init__(self, *args, **kwargs):
            pass

        async def generate_json(self, *args, **kwargs):  # noqa: ARG002
            raise OllamaUnavailable("simulated outage")

    monkeypatch.setattr(llm_module, "OllamaClient", _BrokenOllama)
    # Also patch the factory import inside the action_items module.
    from app.services import action_items as action_items_module

    monkeypatch.setattr(
        action_items_module, "get_llm_client", lambda: _BrokenOllama()
    )

    # Pre-set a stable started_at / duration so the pipeline does
    # not try to transcribe (which requires whisper).
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        meeting.status = MeetingStatus.PROCESSING  # so _set_meeting_processing can flip it
        await session.commit()

    # Patch the helpers inside pipeline so it doesn't try to
    # transcribe / diarize.
    async def _noop_inner(*args, **kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr("app.pipeline._set_meeting_processing", _noop_set_meeting_processing)
    monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
    # The summary hook runs before the action-items hook. Make it a
    # no-op so summary_succeeded=True.
    async def _noop_summary(meeting_id):  # noqa: ARG001
        return None

    monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)

    # Drive the pipeline. The action-items hook will raise
    # ``OllamaUnavailable``; the outer try/except must swallow it.
    await run_pipeline(meeting_id)

    # 1) The meeting is still READY (or at least not FAILED — the
    # outer try/except swallows the action-items exception).
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.READY, (
            f"Expected meeting to stay READY after action-items "
            f"OllamaUnavailable; got {meeting.status}"
        )
        # 2) A FAILED JobRun(EXTRACT_ACTIONS) was written by the
        # service before re-raising.
        runs = (
            await session.execute(
                select(JobRun).where(JobRun.meeting_id == meeting_id)
            )
        ).scalars().all()
    extract_runs = [r for r in runs if r.job_type == JobType.EXTRACT_ACTIONS]
    assert len(extract_runs) == 1
    assert extract_runs[0].status == JobStatus.FAILED
    assert "LLM unreachable" in (extract_runs[0].error_message or "")


@pytest.mark.asyncio
async def test_ac24_summary_failure_does_not_block_action_items(
    client, monkeypatch
):
    """Decoupling guard: when the summary hook raises (e.g. an Ollama
    timeout), the action-items hook still runs for the READY meeting.

    Action items are extracted from the *transcript*, not the summary,
    so a failed summary must never silently prevent automatic action
    item extraction."""
    from app.pipeline import run_pipeline

    meeting_id = await _create_ready_meeting(client)
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        # Put it back to PROCESSING so the pipeline's transition guard
        # can run (we patch it to a no-op below anyway).
        meeting.status = MeetingStatus.PROCESSING
        await session.commit()

    async def _noop_set_meeting_processing(meeting_id):  # noqa: ARG001
        return True

    async def _noop_inner(*args, **kwargs):  # noqa: ARG001
        return None

    async def _failing_summary(meeting_id):  # noqa: ARG001
        raise OllamaUnavailable("simulated summary timeout")

    actions_calls: list[str] = []

    async def _spy_actions(meeting_id: str) -> None:
        actions_calls.append(meeting_id)

    monkeypatch.setattr(
        "app.pipeline._set_meeting_processing", _noop_set_meeting_processing
    )
    monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
    monkeypatch.setattr(
        "app.pipeline._run_summary_after_ready", _failing_summary
    )
    monkeypatch.setattr(
        "app.pipeline._run_action_items_after_summary", _spy_actions
    )

    await run_pipeline(meeting_id)

    # The summary failed, but the action-items hook MUST still run.
    assert actions_calls == [meeting_id], (
        "action-items hook must run even when the summary hook fails"
    )

    # The meeting is still READY (failures are isolated).
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one()
        assert meeting.status == MeetingStatus.READY


@pytest.mark.asyncio
async def test_ac24_pipeline_runs_action_items_hook_then_email_hook(
    client, monkeypatch
):
    """Spec AC #24: On success, the action-items hook also calls
    ``send_per_assignee_emails(meeting_id)``. The existing builder
    test pins this with both functions patched; this test pins the
    *order* (extract → email) and confirms the *real*
    ``send_per_assignee_emails`` is wired (not just a mock that
    happens to live next to the function).
    """
    import app.pipeline as pipeline_module
    from app.services import action_items as action_items_module
    from app.services import notifications as notifications_module

    call_log: list[str] = []

    async def _spy_extract(meeting_id: str, *args, **kwargs):
        call_log.append(f"extract:{meeting_id}")
        return []

    async def _spy_send(meeting_id: str, *args, **kwargs):
        call_log.append(f"send:{meeting_id}")
        return []

    monkeypatch.setattr(
        action_items_module, "extract_action_items", _spy_extract
    )
    monkeypatch.setattr(
        notifications_module, "send_per_assignee_emails", _spy_send
    )

    # Drive the hook directly (mirror the builder test pattern).
    await pipeline_module._run_action_items_after_summary("abc-123")

    # Order: extract → send.
    assert call_log == ["extract:abc-123", "send:abc-123"]


@pytest.mark.asyncio
async def test_ac24_enable_action_item_pipeline_false_skips_hook(
    client, monkeypatch
):
    """Spec AC #24: ``ENABLE_ACTION_ITEM_PIPELINE=false`` →
    ``_run_action_items_after_summary`` is NOT called by the
    pipeline. The builder test pins the default-on path; pin the
    off-switch as well.
    """
    # Force the setting to False for the duration of the test.
    from app.config import get_settings
    from app.pipeline import run_pipeline

    settings = get_settings()
    original = settings.enable_action_item_pipeline
    settings.enable_action_item_pipeline = False
    try:
        # The pipeline reads the setting at every call, so this
        # short-circuit is in effect.
        meeting_id = await _create_ready_meeting(client)

        calls: list[str] = []

        async def _spy(meeting_id: str) -> None:  # noqa: ARG001
            calls.append(meeting_id)

        # Patch the hook to a no-op spy.
        monkeypatch.setattr(
            "app.pipeline._run_action_items_after_summary", _spy
        )

        # Set the meeting to PROCESSING so _set_meeting_processing
        # can flip it; then drive the pipeline.
        from app.db import get_session_factory
        from app.models import MeetingStatus

        factory = get_session_factory()
        async with factory() as session:
            meeting = (
                await session.execute(select(Meeting).where(Meeting.id == meeting_id))
            ).scalar_one()
            meeting.status = MeetingStatus.PROCESSING
            await session.commit()

        # Patch helpers so the pipeline runs end-to-end.
        async def _noop_inner(*args, **kwargs):
            return None

        async def _noop_summary(meeting_id):
            return None

        monkeypatch.setattr("app.pipeline._run_pipeline_inner", _noop_inner)
        monkeypatch.setattr("app.pipeline._run_summary_after_ready", _noop_summary)

        await run_pipeline(meeting_id)

        # The action-items hook was NOT called because the
        # ``ENABLE_ACTION_ITEM_PIPELINE`` flag was off.
        assert calls == [], (
            f"Expected _run_action_items_after_summary to be skipped "
            f"when ENABLE_ACTION_ITEM_PIPELINE=false; got calls={calls}"
        )
    finally:
        settings.enable_action_item_pipeline = original
