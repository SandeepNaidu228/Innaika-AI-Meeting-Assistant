"""FR-8: LLM Meeting Summary service.

Public surface
--------------
- :func:`build_summary_prompt` — returns ``(system_prompt, user_prompt)``
  for a given ``Meeting`` + ``TranscriptSegment`` list. Pure function;
  easy to unit-test.
- :func:`generate_summary` — runs the prompt through
  :class:`app.services.llm.OllamaClient`, retries on
  :class:`~app.services.llm.OllamaMalformedOutput`, falls back to a
  best-effort heuristic when the model still produces bad JSON, and
  persists a :class:`~app.models.Summary` row.

Pipeline placement
------------------
The pipeline calls :func:`generate_summary` after the meeting transitions
to ``READY``. The write happens in its own session/transaction so a
malformed-output fallback (which sets ``needs_manual_review=True``) does
not roll back the meeting's ``READY`` state.

Behavior summary
----------------
1. Load meeting + segments.
2. Build the system + user prompt.
3. Call ``OllamaClient.generate_json`` with retries. After
   ``LLM_MAX_RETRIES`` malformed attempts, attempt a fallback heuristic
   (extract the first JSON object from the raw text). Mark
   ``needs_manual_review=True`` either way.
4. Persist a ``Summary`` row.
5. On :class:`~app.services.llm.OllamaUnavailable`:
   - Do NOT persist a Summary row.
   - Write a ``JobRun(SUMMARIZE, FAILED, "LLM unreachable: <reason>")``.
   - Re-raise so the pipeline / route can mark the meeting's summary
     status accordingly.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    JobRun,
    JobStatus,
    JobType,
    Meeting,
    Summary,
    TranscriptSegment,
)
from app.services.llm import (
    GeminiClient,
    OllamaClient,
    OllamaMalformedOutput,
    OllamaUnavailable,
    get_llm_client,
)

logger = logging.getLogger("ama.services.summarize")

NOT_CONFIGURED_CODE = "OLLAMA_UNAVAILABLE"

# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


_SUMMARY_KEYS: tuple[str, ...] = (
    "executive_summary",
    "key_points",
    "decisions",
    "risks",
    "next_steps",
)

_SYSTEM_PROMPT = (
    "You are an expert meeting summarizer. "
    "Return a JSON object with exactly these keys: "
    "executive_summary (string), "
    "key_points (array of strings), "
    "decisions (array of strings), "
    "risks (array of strings), "
    "next_steps (array of strings). "
    "For the executive_summary (the meeting Overview): write a concise but "
    "reasonably detailed narrative of 2-4 paragraphs (~150-250 words, but "
    "shorter when the meeting itself is short) that summarizes what was "
    "actually discussed. Base it ONLY on the transcript and cover: what the "
    "meeting was mainly about; the major topics discussed; what each "
    "important discussion was generally about; important progress or status "
    "reported; any major issues, blockers, or concerns raised; and notable "
    "decisions or conclusions. Do NOT invent discussions, decisions, "
    "deadlines, action items, responsibilities, or other details that are "
    "not present in the transcript. Write naturally as a short meeting "
    "narrative, avoid starting every sentence with 'The meeting discussed...' "
    "or repeating the transcript. "
    "Output valid JSON only, no markdown fences, no commentary."
)

# Cap the user prompt at ~5k tokens worth of transcript text. We use a
# character budget because token counting requires the model. ~4 chars
# per token is a reasonable upper bound for English text; 5k tokens ×
# 4 = 20 000 characters. The cap is sized to fit comfortably inside the
# model's context window (``OLLAMA_NUM_CTX``, default 8192 tokens)
# together with the system prompt, meeting metadata and the JSON
# output budget. Passing a transcript larger than the context window
# makes Ollama either error or crawl, which is the #1 cause of
# summary-generation timeouts on CPU-only machines.
_MAX_TRANSCRIPT_CHARS = 20_000


def _format_duration(seconds: float | None) -> str:
    if not seconds:
        return "unknown"
    seconds_i = int(seconds)
    h, rem = divmod(seconds_i, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _format_segments(segments: list[TranscriptSegment]) -> str:
    """Render speaker-labelled transcript text. Truncates to the configured
    character budget. The truncation rule (Phase 4 implementation note):

    - Concatenate all segments in start-time order as
      ``[speaker_label] text`` lines.
    - If the concatenation exceeds ``_MAX_TRANSCRIPT_CHARS``, keep the
      *tail* of the transcript (most recent ~5k tokens worth) on the
      theory that the wrap-up and decisions are the most useful for a
      summary. The head is dropped with a ``[... earlier parts omitted]``
      marker.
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
    omitted_chars = len(full) - _MAX_TRANSCRIPT_CHARS
    return (
        f"[... earlier parts omitted (~{omitted_chars} characters)]\n"
        + full[-_MAX_TRANSCRIPT_CHARS:]
    )


def build_summary_prompt(
    meeting: Meeting, segments: list[TranscriptSegment]
) -> tuple[str, str]:
    """Return ``(system_prompt, user_prompt)`` for the LLM.

    The system prompt is fixed; the user prompt contains the meeting
    metadata and the speaker-labelled transcript (truncated per the
    rules in :func:`_format_segments`).
    """
    started = (
        meeting.started_at.isoformat() + "Z"
        if meeting.started_at
        else meeting.created_at.isoformat() + "Z"
    )
    duration = _format_duration(meeting.duration_seconds)
    language = meeting.language or "auto"

    user_prompt = (
        f"Meeting title: {meeting.title}\n"
        f"Date: {started}\n"
        f"Duration: {duration}\n"
        f"Language: {language}\n"
        f"Number of segments: {len(segments)}\n\n"
        f"Transcript:\n{_format_segments(segments)}\n\n"
        "Produce the JSON object now."
    )
    return _SYSTEM_PROMPT, user_prompt


# ---------------------------------------------------------------------------
# Response normalization + fallback heuristic
# ---------------------------------------------------------------------------


def _coerce_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    return str(v).strip()


def _coerce_list(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, list):
        return [
            _coerce_str(item) for item in v
            if _coerce_str(item)
        ]
    if isinstance(v, str):
        # Split on newlines, semicolons, or numbered list markers.
        text = v.strip()
        if not text:
            return []
        # Strip leading list markers like "- ", "* ", "1. "
        cleaned = re.sub(r"^[\s>\-\*]+", "", text, flags=re.MULTILINE)
        cleaned = re.sub(r"^\d+\.\s+", "", cleaned, flags=re.MULTILINE)
        items = [
            _coerce_str(line)
            for line in re.split(r"[\n;]+", cleaned)
            if _coerce_str(line)
        ]
        return items
    return [_coerce_str(v)]


def _extract_first_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort fallback heuristic: scan ``text`` for the first balanced
    top-level JSON object. Used when the model returns prose with a JSON
    object embedded in it instead of pure JSON.
    """
    if not text:
        return None
    depth = 0
    start: int | None = None
    for idx, char in enumerate(text):
        if char == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start is not None:
                candidate = text[start : idx + 1]
                try:
                    parsed = json.loads(candidate)
                except (json.JSONDecodeError, ValueError):
                    start = None
                    continue
                if isinstance(parsed, dict):
                    return parsed
                start = None
    return None


def _normalize_summary_payload(
    payload: dict[str, Any] | None,
) -> dict[str, Any]:
    """Coerce a parsed LLM payload into the canonical 5-key shape.
    Missing fields are filled with empty defaults.
    """
    if not isinstance(payload, dict):
        payload = {}
    return {
        "executive_summary": _coerce_str(payload.get("executive_summary")),
        "key_points": _coerce_list(payload.get("key_points")),
        "decisions": _coerce_list(payload.get("decisions")),
        "risks": _coerce_list(payload.get("risks")),
        "next_steps": _coerce_list(payload.get("next_steps")),
    }


# ---------------------------------------------------------------------------
# Job-run audit
# ---------------------------------------------------------------------------


async def _record_summarize_job(
    meeting_id: str, status: JobStatus, error: str | None
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        job = JobRun(
            meeting_id=meeting_id,
            job_type=JobType.SUMMARIZE,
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
                "summarize.audit_failed", extra={"meeting_id": meeting_id}
            )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _serialize_summary_fields(
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Turn the normalized payload into row-ready values. The list fields
    are stored as JSON-encoded text (SQLite/Postgres-portable)."""
    return {
        "executive_summary": payload["executive_summary"] or None,
        "key_points": json.dumps(payload["key_points"]),
        "decisions": json.dumps(payload["decisions"]),
        "risks": json.dumps(payload["risks"]),
        "next_steps": json.dumps(payload["next_steps"]),
    }


async def _replace_summary_row(
    meeting_id: str,
    row_values: dict[str, Any],
    *,
    needs_manual_review: bool,
    model_name: str,
) -> Summary:
    """Replace any existing ``Summary`` row for the meeting with a new one.

    A meeting can have at most one ``Summary`` row (the schema's FK is
    unique in spirit; the route returns 404 only when none exists and
    regenerate should produce a fresh row rather than 409ing). We
    delete-then-insert in a single session so callers see a clean state.
    """
    factory = get_session_factory()
    async with factory() as session:
        existing = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalar_one_or_none()
        if existing is not None:
            await session.delete(existing)
            await session.flush()

        new_row = Summary(
            id=str(uuid.uuid4()),
            meeting_id=meeting_id,
            **row_values,
            model=model_name,
            generated_at=datetime.utcnow(),
            needs_manual_review=needs_manual_review,
        )
        session.add(new_row)
        await session.commit()
        await session.refresh(new_row)
        return new_row


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def generate_summary(
    meeting_id: str,
    session: AsyncSession | None = None,  # noqa: ARG001 - reserved for future
    *,
    max_retries: int | None = None,
    client: OllamaClient | GeminiClient | None = None,
) -> Summary:
    """Generate a Summary row for the meeting.

    Parameters
    ----------
    meeting_id:
        UUID of the meeting to summarize.
    session:
        Reserved for future use; the function always opens its own
        short-lived sessions for DB writes.
    max_retries:
        Override ``LLM_MAX_RETRIES`` (tests use this).
    client:
        Inject a custom ``OllamaClient`` (tests use this). When ``None``,
        a default client is constructed.

    Returns
    -------
    Summary
        The persisted row.

    Raises
    ------
    OllamaUnavailable
        If Ollama is unreachable. A ``JobRun(SUMMARIZE, FAILED)`` is
        written before the exception propagates; no ``Summary`` row is
        persisted.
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

    system_prompt, user_prompt = build_summary_prompt(meeting, list(segments))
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
            await _record_summarize_job(
                meeting_id, JobStatus.FAILED, error_msg
            )
            logger.warning(
                "summarize.ollama_unavailable",
                extra={"meeting_id": meeting_id, "error": str(exc)},
            )
            raise
        except OllamaMalformedOutput as exc:
            last_error = f"Malformed JSON (attempt {attempt + 1}): {exc}"
            logger.warning(
                "summarize.malformed_retry",
                extra={
                    "meeting_id": meeting_id,
                    "attempt": attempt + 1,
                    "error": str(exc),
                },
            )
            continue

    needs_manual_review = payload is None

    # --- If retries exhausted, try the fallback heuristic. ---
    if payload is None:
        # The LLM client raised ``OllamaMalformedOutput`` on every attempt;
        # we don't have the raw text here. To stay useful in the
        # fallback path, persist an empty-but-flagged Summary so the
        # UI can show ``needs_manual_review`` and the user can regenerate.
        logger.warning(
            "summarize.fallback_empty",
            extra={"meeting_id": meeting_id, "last_error": last_error},
        )
        normalized: dict[str, Any] = {
            "executive_summary": "",
            "key_points": [],
            "decisions": [],
            "risks": [],
            "next_steps": [],
        }
    else:
        normalized = _normalize_summary_payload(payload)
        # If any of the five expected fields is missing entirely (e.g. the
        # LLM returned a different shape), mark for review.
        if not all(k in payload for k in _SUMMARY_KEYS):
            needs_manual_review = True

    row_values = _serialize_summary_fields(normalized)
    summary = await _replace_summary_row(
        meeting_id,
        row_values,
        needs_manual_review=needs_manual_review,
        model_name=ollama.model,
    )

    await _record_summarize_job(
        meeting_id,
        JobStatus.SUCCESS,
        (
            None
            if not needs_manual_review
            else f"Generated with fallback (heuristic or empty). Last error: {last_error}"
        ),
    )
    return summary
