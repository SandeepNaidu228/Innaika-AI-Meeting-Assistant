"""FR-9: LLM action item extraction (Ollama JSON mode + NL deadline parser).

Public surface
--------------
:func:`build_extraction_prompt(meeting, segments) -> tuple[str, str]`
    Returns ``(system_prompt, user_prompt)`` for the LLM. Pure
    function; easy to unit-test.

:func:`extract_action_items(meeting_id, session=None, *, max_retries=2, client=None) -> list[ActionItem]`
    Loads the meeting + transcript, calls Ollama, parses the
    ``(task, owner_name, due_text, source_text)`` tuples, resolves
    ``owner_name`` against the ``User`` table, and runs the Phase 2
    NL deadline parser on ``due_text``. Persists one
    :class:`ActionItem` row per item.

Pipeline placement
------------------
The pipeline calls :func:`extract_action_items` after the meeting
reaches ``READY`` (and after the summary is generated). A failure
in the extractor does NOT roll back the meeting's ``READY`` state;
the spec keeps the transcript useful even when action items cannot
be derived.

Behavior summary
----------------
1. Load meeting + segments (and a fresh session if ``session`` is
   not provided).
2. Build the system + user prompt.
3. Call :class:`app.services.llm.OllamaClient` with retries
   (``1 + max_retries`` attempts). On
   :class:`~app.services.llm.OllamaUnavailable` the function
   records a ``JobRun(EXTRACT_ACTIONS, FAILED)`` and re-raises.
4. On all-malformed, create a single
   :class:`Notification(kind=ACTION_ITEM_ASSIGNED, status=QUEUED)`
   for the meeting's organizer (or the first user with an email)
   and return an empty list. The Notification is the FR-9 "flag for
   manual review" mechanism.
5. For each item in the parsed ``items`` array:
   - Run :func:`app.services.deadlines.parse_deadline` on
     ``due_text``. If confidence >= 0.5, set ``due_date`` and
     ``due_date_source=NL_PARSER``. Otherwise set ``due_date=NULL``
     and ``due_date_source=LLM``.
   - Run :func:`app.services.owner_match.resolve_owner` on
     ``owner_name``. Store the resolved ``owner_id`` (or None) and
     the raw name.
   - Persist an :class:`ActionItem` row with ``status=OPEN`` and
     ``confidence=min(llm_conf, deadline_conf)``.
6. Return the list of created rows.

Tests
-----
- ``tests/test_action_items.py`` (happy path, retries, malformed
  fallback, Ollama unavailable, confidence semantics, owner
  resolution).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    ActionItem,
    ActionItemStatus,
    DueDateSource,
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    Notification,
    NotificationChannel,
    NotificationKind,
    NotificationStatus,
    Participant,
    ParticipantRole,
    TranscriptSegment,
    User,
)
from app.services.deadlines import (
    MIN_TRUSTED_CONFIDENCE,
    parse_deadline,
)
from app.services.llm import (
    GeminiClient,
    OllamaClient,
    OllamaMalformedOutput,
    OllamaUnavailable,
    get_llm_client,
)
from app.services.owner_match import resolve_owner

logger = logging.getLogger("ama.services.action_items")

# Confidence floor for trusting the NL deadline parser (mirrors the
# value in services/deadlines.py for self-documentation).
MIN_DEADLINE_CONFIDENCE: float = MIN_TRUSTED_CONFIDENCE


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


# Character budget for the transcript rendered into the extraction
# prompt (see :func:`_format_segments`). Sized to fit the model's
# context window (``OLLAMA_NUM_CTX``) together with the system prompt
# and the JSON output budget.
_MAX_TRANSCRIPT_CHARS = 20_000


_SYSTEM_PROMPT = (
    "You are an expert at extracting action items from meeting transcripts. "
    "Return a JSON object with a single key 'items' (an array). "
    "Each item must have these keys: "
    "'task' (a short imperative sentence describing what needs to be done), "
    "'owner_name' (the person assigned to the task as it appears in the "
    "transcript, or null if no owner is mentioned), "
    "'due_text' (a natural-language deadline phrase such as 'by next Friday' "
    "or '2026-08-15' or null if no deadline is mentioned), "
    "'source_text' (a short verbatim snippet of the transcript from which "
    "this item was extracted). "
    "Output valid JSON only, no markdown fences, no commentary. "
    "If the transcript contains no action items, return {\"items\": []}."
)


def _format_segments(segments: list[TranscriptSegment]) -> str:
    """Render speaker-labelled transcript text. Truncates to a safe
    character budget so the user prompt stays inside the model's
    context window (``OLLAMA_NUM_CTX``, default 8192 tokens).

    Truncation rule: if the concatenation exceeds 20 000 characters
    (~5k tokens), keep the *tail* (most recent conversation) on the
    theory that later turns are more likely to contain action items.
    """
    lines: list[str] = []
    for seg in segments:
        speaker = seg.speaker_name or seg.speaker_label or "SPEAKER"
        text = (seg.text or "").strip()
        if not text:
            continue
        lines.append(f"[{speaker}] {text}")
    full = "\n".join(lines)
    if len(full) <= _MAX_TRANSCRIPT_CHARS:
        return full
    omitted = len(full) - _MAX_TRANSCRIPT_CHARS
    return (
        f"[... earlier parts omitted (~{omitted} characters)]\n"
        + full[-_MAX_TRANSCRIPT_CHARS:]
    )


def build_extraction_prompt(
    meeting: Meeting, segments: list[TranscriptSegment]
) -> tuple[str, str]:
    """Return ``(system_prompt, user_prompt)`` for the action-item
    extractor.

    The system prompt is the fixed FR-9 prompt (see ``_SYSTEM_PROMPT``).
    The user prompt contains the meeting metadata + the speaker-labelled
    transcript (truncated to a safe budget).
    """
    started = (
        meeting.started_at.isoformat() + "Z"
        if meeting.started_at
        else meeting.created_at.isoformat() + "Z"
    )
    duration_s = meeting.duration_seconds
    duration = (
        f"{int(duration_s // 60)}m {int(duration_s % 60)}s"
        if duration_s
        else "unknown"
    )

    user_prompt = (
        f"Meeting title: {meeting.title}\n"
        f"Date: {started}\n"
        f"Duration: {duration}\n"
        f"Number of segments: {len(segments)}\n\n"
        f"Transcript:\n{_format_segments(segments)}\n\n"
        "Extract every action item mentioned in the transcript. "
        "Return the JSON object now."
    )
    return _SYSTEM_PROMPT, user_prompt


# ---------------------------------------------------------------------------
# Response normalization
# ---------------------------------------------------------------------------


def _coerce_items(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Coerce the LLM payload to a list of action item dicts.

    Missing ``task`` is treated as an empty string (the row is
    skipped by the caller if ``task`` is empty). ``owner_name`` and
    ``due_text`` may be ``None``. ``source_text`` defaults to an
    empty string when missing.
    """
    if not isinstance(payload, dict):
        return []
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    coerced: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        coerced.append(
            {
                "task": str(item.get("task") or "").strip(),
                "owner_name": (
                    str(item["owner_name"]).strip()
                    if item.get("owner_name") is not None
                    else None
                ),
                "due_text": (
                    str(item["due_text"]).strip()
                    if item.get("due_text") is not None
                    else None
                ),
                "source_text": (
                    str(item.get("source_text") or "").strip()
                ),
            }
        )
    return coerced


# ---------------------------------------------------------------------------
# Job-run audit + manual-review notification
# ---------------------------------------------------------------------------


async def _record_extract_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    """Write a ``JobRun(EXTRACT_ACTIONS)`` row in its own session."""
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.EXTRACT_ACTIONS,
            status=status,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            error_message=error,
        )
        session.add(job)
        try:
            await session.commit()
        except Exception:  # noqa: BLE001
            await session.rollback()
            logger.exception(
                "action_items.audit_failed", extra={"meeting_id": meeting_id}
            )


async def _flag_meeting_for_manual_review(meeting_id: str) -> None:
    """Create a single ACTION_ITEM_ASSIGNED ``Notification`` for the
    meeting's organizer (or the first user with an email) so the UI
    can show a manual-review banner.

    The notification is ``QUEUED`` (no SMTP attempt — the spec only
    requires the row exists so the UI can render the warning).
    """
    factory = get_session_factory()
    async with factory() as session:
        meeting = (
            await session.execute(select(Meeting).where(Meeting.id == meeting_id))
        ).scalar_one_or_none()
        if meeting is None:
            return

        # Find the organizer's email (preferred) or fall back to the
        # first user with an email address.
        recipient_email: str | None = None
        user_id: str | None = None
        organizer = (
            await session.execute(
                select(Participant).where(
                    Participant.meeting_id == meeting_id,
                    Participant.role == ParticipantRole.ORGANIZER,
                )
            )
        ).scalars().first()
        if organizer is not None and organizer.email:
            recipient_email = organizer.email
        else:
            user = (
                await session.execute(
                    select(User)
                    .order_by(User.created_at)
                    .limit(1)
                )
            ).scalars().first()
            if user is not None:
                recipient_email = user.email
                user_id = user.id
        if not recipient_email:
            # No organizer + no user with email — create a row with an
            # empty recipient so the audit trail still records the flag.
            recipient_email = ""

        notification = Notification(
            id=str(uuid.uuid4()),
            meeting_id=meeting_id,
            user_id=user_id,
            recipient_email=recipient_email,
            channel=NotificationChannel.EMAIL,
            kind=NotificationKind.ACTION_ITEM_ASSIGNED,
            subject=(
                f"Manual review required: action items for meeting {meeting.title}"
            ),
            status=NotificationStatus.QUEUED,
            error_message=(
                "LLM action item extractor returned malformed JSON; "
                "action items must be reviewed manually."
            ),
            sent_at=None,
        )
        session.add(notification)
        try:
            await session.commit()
        except Exception:  # noqa: BLE001
            await session.rollback()
            logger.exception(
                "action_items.manual_review_flag_failed",
                extra={"meeting_id": meeting_id},
            )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


async def _persist_items(
    meeting_id: str,
    items: list[dict[str, Any]],
) -> list[ActionItem]:
    """Create one ``ActionItem`` row per parsed item.

    For each item:
    - Run the NL deadline parser on ``due_text``. If confidence
      >= 0.5, set ``due_date`` and ``due_date_source=NL_PARSER``.
      Otherwise set ``due_date=NULL`` and ``due_date_source=LLM``.
    - Run :func:`resolve_owner` on ``owner_name``. Store the
      resolved ``owner_id`` (or None) and the raw name as
      ``owner_name_raw``.
    - The persisted ``confidence`` is the minimum of the LLM
      implicit confidence (we don't have a per-item LLM score; we
      use 1.0 by default) and the deadline parser's confidence.
    """
    factory = get_session_factory()
    created: list[ActionItem] = []
    async with factory() as session:
        for item in items:
            task = item["task"]
            if not task:
                # Skip empty tasks (LLM garbage or noise).
                continue

            due_text = item.get("due_text")
            due_date_value: datetime | None = None
            due_date_source: DueDateSource = DueDateSource.LLM
            deadline_conf: float = 1.0
            if due_text:
                parsed_date, conf = parse_deadline(due_text)
                if parsed_date is not None and conf >= MIN_DEADLINE_CONFIDENCE:
                    due_date_value = datetime(
                        parsed_date.year,
                        parsed_date.month,
                        parsed_date.day,
                    )
                    due_date_source = DueDateSource.NL_PARSER
                    deadline_conf = conf
                else:
                    # Per spec: confidence < 0.5 falls back to
                    # due_date=NULL and due_date_source="LLM" (raw text only).
                    due_date_value = None
                    due_date_source = DueDateSource.LLM
                    deadline_conf = conf if parsed_date is not None else 0.0

            owner = None
            owner_conf: float = 0.0
            if item.get("owner_name"):
                owner, owner_conf = await resolve_owner(
                    item["owner_name"], session
                )

            # Combine confidences: take the minimum so a low deadline
            # or owner resolution does not get masked by a high other.
            combined_conf = min(deadline_conf, owner_conf) if owner_conf else deadline_conf

            row = ActionItem(
                id=str(uuid.uuid4()),
                meeting_id=meeting_id,
                task=task,
                owner_id=owner.id if owner is not None else None,
                owner_name_raw=item.get("owner_name") or None,
                due_date=due_date_value,
                due_date_source=due_date_source,
                status=ActionItemStatus.OPEN,
                confidence=combined_conf,
                source_text=item.get("source_text") or None,
            )
            session.add(row)
            created.append(row)
        await session.commit()
        for row in created:
            await session.refresh(row)
    return created


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def extract_action_items(
    meeting_id: str,
    session: AsyncSession | None = None,  # noqa: ARG001 - reserved
    *,
    max_retries: int | None = None,
    client: OllamaClient | GeminiClient | None = None,
) -> list[ActionItem]:
    """Run the FR-9 action item extractor for one meeting.

    Parameters
    ----------
    meeting_id:
        UUID of the meeting to process.
    session:
        Reserved for future use; the function always opens its own
        short-lived sessions for DB writes.
    max_retries:
        Override ``LLM_MAX_RETRIES`` (tests use this).
    client:
        Inject a custom :class:`OllamaClient` (tests use this). When
        ``None``, a default client is constructed.

    Returns
    -------
    list[ActionItem]
        The persisted rows (one per parsed item). Empty when the
        LLM returned no items or when all attempts were malformed.

    Raises
    ------
    OllamaUnavailable
        If Ollama is unreachable. A ``JobRun(EXTRACT_ACTIONS,
        FAILED)`` is written before the exception propagates; no
        action items are persisted.
    """
    settings = get_settings()
    retries = max_retries if max_retries is not None else settings.llm_max_retries

    factory = get_session_factory()

    # --- Load meeting + segments in their own short-lived session. ---
    async with factory() as db_session:
        meeting = (
            await db_session.execute(
                select(Meeting).where(Meeting.id == meeting_id)
            )
        ).scalar_one_or_none()
        if meeting is None:
            raise ValueError(f"Meeting {meeting_id} not found")
        segments = (
            await db_session.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == meeting_id)
                .order_by(TranscriptSegment.start_time)
            )
        ).scalars().all()

    system_prompt, user_prompt = build_extraction_prompt(meeting, list(segments))
    ollama = client or get_llm_client()

    # --- Try up to (1 + retries) times. ---
    last_error: str | None = None
    payload: dict[str, Any] | None = None
    for attempt in range(retries + 1):
        try:
            payload = await ollama.generate_json(
                prompt=user_prompt,
                system=system_prompt,
            )
            break
        except OllamaUnavailable as exc:
            # Don't retry on transport / HTTP errors; surface immediately.
            error_msg = f"LLM unreachable: {exc}"
            await _record_extract_job(meeting_id, JobStatus.FAILED, error_msg)
            logger.warning(
                "action_items.ollama_unavailable",
                extra={"meeting_id": meeting_id, "error": str(exc)},
            )
            raise
        except OllamaMalformedOutput as exc:
            last_error = f"Malformed JSON (attempt {attempt + 1}): {exc}"
            logger.warning(
                "action_items.malformed_retry",
                extra={
                    "meeting_id": meeting_id,
                    "attempt": attempt + 1,
                    "error": str(exc),
                },
            )
            continue

    if payload is None:
        # All retries exhausted: flag the meeting for manual review
        # and return an empty list (the spec's "needs_manual_review"
        # propagation path).
        logger.warning(
            "action_items.all_malformed",
            extra={"meeting_id": meeting_id, "last_error": last_error},
        )
        await _flag_meeting_for_manual_review(meeting_id)
        await _record_extract_job(
            meeting_id,
            JobStatus.SUCCESS,
            f"Generator returned malformed JSON on all {retries + 1} attempts; "
            f"flagged for manual review. Last error: {last_error}",
        )
        return []

    items = _coerce_items(payload)
    if not items:
        await _record_extract_job(
            meeting_id,
            JobStatus.SUCCESS,
            "LLM returned no action items.",
        )
        return []

    created = await _persist_items(meeting_id, items)
    await _record_extract_job(
        meeting_id,
        JobStatus.SUCCESS,
        None,
    )
    return created

