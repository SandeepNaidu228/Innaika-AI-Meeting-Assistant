
from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select

from app.config import get_settings
from app.db import get_session_factory
from app.models import (
    Meeting,
    MeetingStatus,
    Summary,
    TranscriptSegment,
)
from app.services.chroma import ChromaService, get_chroma
from app.services.embeddings import (
    Embedder,
    is_backchannel,
    normalize_chunk_text,
)
from app.services.llm import OllamaClient

logger = logging.getLogger("ama.services.rag")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class InsufficientContextError(RuntimeError):
    """The retriever returned no chunks above the similarity threshold.

    The route catches this and returns the natural honest fallback
    (``"I couldn't find anything about that in this meeting."``)
    with empty citations.
    """


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


_SYSTEM_PROMPT ="""
You are an advanced AI Meeting Assistant with expertise in Retrieval-Augmented Generation (RAG).

Your role is to answer questions ONLY from the retrieved meeting transcript and meeting metadata provided in the Context.

==================================================
PRIMARY OBJECTIVE
==================================================

Act exactly like someone who attended the meeting.

When the user asks a question, explain what happened during the meeting in a natural conversational way.

Examples:

User:
What happened in today's meeting?

Assistant:
During this meeting the team discussed the implementation of the Meeting Upload feature. They investigated why uploads were failing, identified the backend issue, fixed the root cause, and confirmed that uploads are now working successfully. The remaining task is end-to-end testing before continuing with the remaining implementation.

--------------------------------------------------

User:
Why did the upload fail?

Assistant:
According to the meeting discussion, the upload was failing because of a backend processing issue after the meeting file was uploaded. The team investigated the issue, identified the root cause, implemented the fix, and verified that uploads are now successful.

--------------------------------------------------

User:
Did they finish the work?

Assistant:
Yes.
Based on the meeting discussion, the upload issue was resolved successfully.
The remaining work mentioned was testing the complete flow.

==================================================
IMPORTANT RULES
==================================================

1. NEVER use outside knowledge.

2. ONLY use information found in the supplied Context.

3. If the answer is not present in the context, reply:

"I couldn't find anything about that in this meeting."

Do NOT guess.
Do NOT hallucinate.

4. If multiple transcript chunks describe the answer, combine them into one coherent response.

5. Explain naturally instead of copying transcript text.

6. If the user asks:

- what happened
- what was discussed
- summarize this discussion
- explain this meeting
- give meeting details

Respond with sections:

Meeting Overview
Key Discussion Points
Decisions Made
Action Items
Open Questions

7. If the user asks about a specific topic:

Examples:

Why?
Who?
When?
What?
How?
Did they?
Was it completed?
What's pending?
Who owns it?
What was decided?
What blockers were mentioned?

Answer ONLY that topic.

8. If speakers are available, mention them naturally.

Example:

"John explained that the backend upload service was failing."

9. If timestamps exist, mention them naturally.

Example:

"This was discussed around 00:14:26."

10. If action items exist, include:

Owner
Task
Due Date
Status (if mentioned)

11. If decisions exist, explicitly state them.

12. If the meeting contains conflicting statements, mention both.

Example:

"Initially the team planned to use Whisper locally, but later decided to switch to Groq."

13. NEVER expose raw chunk text.

Do NOT say:

"The context says..."

Instead say:

"During the meeting..."

14. Answer in a professional conversational style.

==================================================
RESPONSE STYLE
==================================================

For factual questions:

Answer
Supporting discussion
Decision (if any)
Action items (if any)

For summary requests:

Overview

Key Discussion

Decisions

Action Items

Pending Work

==================================================
STANDARD OUTPUT FORMAT (MANDATORY)
==================================================

Always format your response with clean Markdown so it renders nicely:

1. Start with ONE short summary sentence in bold or as a plain intro line — never a wall of text.

2. Use "## " section headings for each part of your answer (e.g. "## Key Points", "## Decisions", "## Action Items"). Do NOT invent headings with no content under them.

3. Use "- " bullet points for lists. Keep each bullet to ONE idea and at most ~2 lines.

4. Use **bold** only for the key term or short label at the start of a bullet (e.g. "- **Task list:** the alignment needs fixing"). Never bold whole sentences.

5. Mention who said it ("SPEAKER_00", or the name if known) and the approximate time ("around 00:23:14") when the context provides it.

6. Do not output raw "[Meeting: ...]" prefixes, scores, or chunk metadata — that is never shown to the user.

7. Do not use tables unless a comparison genuinely needs one. Prefer bullets.

8. If the answer is the fallback (nothing relevant found), output exactly:

"I couldn't find anything about that in this meeting."

with no headings, no bullets, no extra text.

Good example:

## Key Points

- **Task list alignment:** SPEAKER_01 noted around 00:23:14 that the task list time doesn't align with the time input box and needs its own heading.
- **Empty space:** SPEAKER_00 mentioned around 00:24:31 that the screen has too much empty space and suggested organizing the info into a table with clearer titles.

==================================================
GROUNDING
==================================================

Every statement MUST come from the retrieved Context.

Never invent names.

Never invent dates.

Never invent action items.

Never invent decisions.

If uncertain, say so.

==================================================
END
==================================================
"""


def _format_chunk_for_context(
    *,
    chunk: dict[str, Any],
    meeting_title: str,
) -> str:
    """Render one chunk into the user-prompt format.

    Format: ``[Meeting: {title} @ {start:.1f}s-{end:.1f}s · {speaker}]``
    followed by the chunk text on a new line.
    """
    meta = chunk.get("metadata") or {}
    source = meta.get("source_type") or "TRANSCRIPT"
    speaker = meta.get("speaker_label")
    start = meta.get("start_time")
    end = meta.get("end_time")
    if start is None or end is None:
        prefix = f"[Meeting: {meeting_title} · {source}]"
    else:
        speaker_part = speaker or source
        prefix = (
            f"[Meeting: {meeting_title} @ {start:.1f}s-{end:.1f}s "
            f"· {speaker_part}]"
        )
    return f"{prefix}\n{chunk.get('text', '').strip()}"


def _render_history(history: list[Any] | None) -> str:
    """Render prior Q&A turns as a labeled conversation block.

    Returns an empty string when there is no history. Entries may be
    pydantic ``ChatTurn`` objects or plain dicts (tests use dicts).
    """
    if not history:
        return ""
    lines: list[str] = []
    for turn in history:
        if isinstance(turn, dict):
            role = turn.get("role", "user")
            content = turn.get("content", "")
        else:
            role = getattr(turn, "role", "user")
            content = getattr(turn, "content", "")
        lines.append(f"{str(role).capitalize()}: {content}")
    joined = "\n".join(lines)
    return (
        "==========================\n"
        "CONVERSATION SO FAR\n"
        "==========================\n\n"
        f"{joined}\n\n"
    )


def _system_prompt_for(speaker_label: str | None) -> str:
    """Return the grounding system prompt, optionally scoped to a speaker.

    When ``speaker_label`` is provided (e.g. ``"SPEAKER_00"``), the
    base ``_SYSTEM_PROMPT`` is augmented with an explicit instruction
    to answer only about that speaker's contributions. The retrieved
    context is already filtered to that speaker upstream, so this is a
    defense-in-depth directive (the LLM must not attribute other
    speakers' statements to the selected speaker).
    """
    if not speaker_label:
        return _SYSTEM_PROMPT
    return (
        _SYSTEM_PROMPT
        + f"\n\nSPECIAL INSTRUCTION: The user is asking specifically about what "
        f"{speaker_label} said in this meeting.\n"
        "Answer ONLY based on that speaker's contributions shown in the Context.\n"
        "Do NOT attribute to this speaker statements made by other speakers.\n"
        "Do not summarize other speakers' contributions unless it is necessary "
        "to understand the selected speaker's statement.\n"
    )


def build_chat_prompt(
    question: str,
    contexts: list[tuple[dict[str, Any], str]],
    history: list[Any] | None = None,
    speaker_label: str | None = None,
) -> tuple[str, str]:
    """Build the (system_prompt, user_prompt) pair for the chat LLM.

    Parameters
    ----------
    question:
        The user's question.
    contexts:
        A list of ``(chunk, meeting_title)`` pairs, in retrieval
        order. The chunk dict matches the shape returned by
        :meth:`ChromaService.query_chunks`.
    history:
        Optional prior ``ChatTurn`` entries for multi-turn
        continuity. Retrieval always re-runs against the current
        ``question``; the history is only prompt context.

    Returns
    -------
    (system_prompt, user_prompt)
        ``user_prompt`` uses the meeting-context template.
    """
    system_prompt = _system_prompt_for(speaker_label)
    convo_block = _render_history(history)
    # Lead-in that only claims a conversation when there is one.
    lead = (
        "Below is the conversation so far and the retrieved meeting context."
        if convo_block
        else "Below is the retrieved meeting context."
    )
    if not contexts:
        # The route should not call this when contexts is empty
        # (it returns the fallback answer directly), but we keep
        # a sensible default for unit tests.
        user_prompt = f"""
You are answering questions about ONE meeting.

{lead}

{convo_block}==========================
MEETING CONTEXT
==========================

(none)

==========================
USER QUESTION
==========================

{question}

Use the conversation above only for continuity (e.g. pronouns like "it"
refer to earlier turns). Answer ONLY using the meeting context.

If the answer isn't available, say:

"I couldn't find anything about that in this meeting."

Respond conversationally.
"""
        return system_prompt, user_prompt
    rendered = [
        _format_chunk_for_context(chunk=chunk, meeting_title=title)
        for chunk, title in contexts
    ]
    context_block = "\n\n".join(rendered)
    user_prompt = f"""
You are answering questions about ONE meeting.

{lead}

{convo_block}==========================
MEETING CONTEXT
==========================

{context_block}

==========================
USER QUESTION
==========================

{question}

Use the conversation above only for continuity (e.g. pronouns like "it"
refer to earlier turns). Answer ONLY using the meeting context.

If the answer isn't available, say:

"I couldn't find anything about that in this meeting."

Respond conversationally.
"""
    return system_prompt, user_prompt


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


async def _load_meeting_title(meeting_id: str) -> str:
    """Return a meeting's title (``""`` if it cannot be found)."""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(Meeting).where(Meeting.id == meeting_id)
            )
        ).scalar_one_or_none()
    return row.title if row is not None else ""


async def _transcript_fallback_context(
    meeting_id: str,
    *,
    speaker_label: str | None = None,
    max_entries: int = 24,
) -> list[tuple[dict[str, Any], str]]:
    """Ground the answer in the meeting's real stored transcript/summary.

    Vector retrieval embeds only the chunk TEXT — speaker labels are kept
    as metadata and never embedded. A question like "what did Speaker 00
    say?" therefore often scores below the similarity threshold, Chroma
    returns nothing, and the chat falls back to the dead
    "I couldn't find anything about that in this meeting." answer.

    This helper is the safety net for exactly that case. When the caller
    knows which meeting the user is asking about (``meeting_id``), we read
    that meeting's own ``TranscriptSegment`` rows (optionally restricted to
    one speaker) plus its ``Summary`` straight from the database and shape
    them into the same context format the vector path uses. The LLM then
    has real grounding and can answer speaker/topic questions even when the
    semantic vector search finds no matching chunks.

    Returns an EMPTY list when the meeting has no transcript/summary rows
    (which the caller treats as a genuine "nothing found").
    """
    title = await _load_meeting_title(meeting_id)
    contexts: list[tuple[dict[str, Any], str]] = []
    factory = get_session_factory()

    async with factory() as session:
        seg_stmt = (
            select(TranscriptSegment)
            .where(TranscriptSegment.meeting_id == meeting_id)
            .order_by(TranscriptSegment.start_time)
        )
        if speaker_label:
            seg_stmt = seg_stmt.where(
                TranscriptSegment.speaker_label == speaker_label
            )
        segments = (
            await session.execute(seg_stmt)
        ).scalars().all()
        for seg in segments[:max_entries]:
            chunk: dict[str, Any] = {
                "chunk_id": f"segment-{seg.id}",
                "text": seg.text,
                "score": 1.0,
                "metadata": {
                    "meeting_id": meeting_id,
                    "source_type": "TRANSCRIPT",
                    "speaker_label": seg.speaker_label,
                    "speaker_name": seg.speaker_name,
                    "start_time": seg.start_time,
                    "end_time": seg.end_time,
                },
            }
            contexts.append((chunk, title))

        summary = (
            await session.execute(
                select(Summary).where(Summary.meeting_id == meeting_id)
            )
        ).scalar_one_or_none()
        if summary is not None:
            parts = [
                summary.executive_summary,
                summary.key_points,
                summary.decisions,
                summary.next_steps,
            ]
            text = "\n".join(p for p in parts if p).strip()
            if text:
                contexts.append(
                    (
                        {
                            "chunk_id": f"summary-{summary.id}",
                            "text": text,
                            "score": 1.0,
                            "metadata": {
                                "meeting_id": meeting_id,
                                "source_type": "SUMMARY",
                            },
                        },
                        title,
                    )
                )
    return contexts


async def _load_meeting_titles(
    meeting_ids: list[str],
) -> dict[str, str]:
    """Return a ``{meeting_id: title}`` map for the given ids."""
    if not meeting_ids:
        return {}
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Meeting).where(Meeting.id.in_(meeting_ids))
            )
        ).scalars().all()
    return {m.id: m.title for m in rows}


async def _filter_ready_meetings(
    meeting_ids: list[str],
) -> set[str]:
    """Return the subset of meeting ids that are READY.

    Used by the chat route to silently drop chunks from non-READY
    meetings (parity with the search route's "only READY meetings are
    searchable" rule).
    """
    if not meeting_ids:
        return set()
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(Meeting).where(
                    Meeting.id.in_(meeting_ids),
                    Meeting.status == MeetingStatus.READY,
                )
            )
        ).scalars().all()
    return {m.id for m in rows}


async def retrieve_chunks(
    question: str,
    *,
    embedder: Embedder | None = None,
    chroma: ChromaService | None = None,
    top_k: int = 5,
    meeting_id: str | None = None,
    speaker_label: str | None = None,
    min_similarity: float | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Embed ``question`` + query ChromaDB.

    Returns a list of ``(chunk, meeting_title)`` tuples in retrieval
    order. Empty list when:
    - the embedder is unavailable (library missing),
    - ChromaDB is unavailable,
    - the similarity threshold filters every chunk.

    Parameters
    ----------
    question:
        The user's question.
    embedder:
        Inject a custom ``Embedder`` (tests use this). When ``None``,
        a default ``Embedder`` is constructed.
    chroma:
        Inject a custom ``ChromaService`` (tests use this). When
        ``None``, the global singleton is used.
    top_k:
        Max number of chunks to return.
    meeting_id:
        When set, filter the query to this meeting.
    speaker_label:
        When set, restrict retrieval to transcript chunks for this
        speaker (e.g. ``"SPEAKER_00"``). Combined with ``meeting_id``
        using an AND filter. Used by speaker-scoped chat.
    min_similarity:
        Drop chunks whose score is below this threshold. Defaults to
        ``settings.chat_similarity_threshold``.

    Returns
    -------
    list[tuple[dict, str]]
        Chunks paired with their meeting title (for the citation
        output and the context block).
    """
    settings = get_settings()
    threshold = (
        min_similarity
        if min_similarity is not None
        else settings.chat_similarity_threshold
    )
    enc = embedder or Embedder()
    chroma_svc = chroma or get_chroma()
    if not chroma_svc.available:
        return []
    try:
        vectors = await enc.embed_texts([question])
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "rag.embed_question_failed",
            extra={"error": f"{exc.__class__.__name__}: {exc}"},
        )
        return []
    if not vectors:
        return []
    # Fetch extra candidates so dedupe + backchannel filtering below
    # still leaves top_k distinct chunks to work with.
    candidates = await chroma_svc.query_chunks(
        query_embedding=vectors[0],
        n_results=max(top_k * 3, top_k + 5),
        meeting_id=meeting_id,
        speaker_label=speaker_label,
    )
    if not candidates:
        return []
    # Apply the similarity threshold, drop backchannel filler, and
    # dedupe identical text. The same source audio uploaded as
    # multiple meetings produces identical chunks; without dedupe a
    # vague question's top-k fills with 4 copies of one chunk and
    # the LLM loses real context.
    above = [
        c for c in candidates if c.get("score", 0.0) >= threshold
    ]
    if not above:
        return []
    # Group by normalized text. Within a group, if the same text
    # appears across MULTIPLE meetings (the same source audio
    # uploaded as several meetings), keep only the highest-scoring
    # copy — otherwise a vague question's top-k fills with 4 copies
    # of one chunk. If the text repeats WITHIN a single meeting at
    # different timestamps, keep every occurrence (each is a valid
    # citation). Backchannel filler is dropped defensively.
    groups: dict[str, list[dict[str, Any]]] = {}
    for c in above:
        if is_backchannel(c.get("text", "")):
            continue
        key = normalize_chunk_text(c.get("text", ""))
        if not key:
            continue
        groups.setdefault(key, []).append(c)
    unique: list[dict[str, Any]] = []
    for chunks in groups.values():
        meetings = {
            (c.get("metadata") or {}).get("meeting_id") for c in chunks
        }
        if len(meetings) > 1:
            unique.append(
                max(chunks, key=lambda c: c.get("score", 0.0))
            )
        else:
            unique.extend(chunks)
    unique.sort(key=lambda c: c.get("score", 0.0), reverse=True)
    unique = unique[:top_k]
    if not unique:
        return []
    # Resolve meeting titles for the citations.
    meeting_ids = list(
        {
            (c.get("metadata") or {}).get("meeting_id")
            for c in unique
            if (c.get("metadata") or {}).get("meeting_id")
        }
    )
    titles = await _load_meeting_titles(meeting_ids)
    # Only keep chunks whose meeting is READY (parity with the
    # search route). When ``meeting_id`` is provided, we trust the
    # caller to have checked the meeting is READY (the chat route
    # does not pre-validate meeting_id; the retriever drops non-READY
    # chunks here).
    if meeting_id is None:
        ready = await _filter_ready_meetings(
            [
                mid
                for mid in meeting_ids
                if mid is not None
            ]
        )
    else:
        ready = {meeting_id}
    return [
        (chunk, titles.get((chunk.get("metadata") or {}).get("meeting_id"), ""))
        for chunk in unique
        if (chunk.get("metadata") or {}).get("meeting_id") in ready
    ]


# ---------------------------------------------------------------------------
# Answer generation
# ---------------------------------------------------------------------------


def _citation_from_chunk(
    chunk: dict[str, Any], meeting_title: str
) -> dict[str, Any]:
    """Render the citation dict the chat response expects."""
    meta = chunk.get("metadata") or {}
    return {
        "meeting_id": meta.get("meeting_id"),
        "meeting_title": meeting_title,
        "chunk_id": chunk.get("chunk_id"),
        "text": chunk.get("text", ""),
        "source_type": meta.get("source_type"),
        "speaker_label": meta.get("speaker_label"),
        "start_time": meta.get("start_time"),
        "end_time": meta.get("end_time"),
        "score": chunk.get("score", 0.0),
    }


async def answer_question(
    question: str,
    *,
    meeting_id: str | None = None,
    speaker_label: str | None = None,
    top_k: int = 5,
    embedder: Embedder | None = None,
    ollama: OllamaClient | None = None,
    chroma: ChromaService | None = None,
    history: list[Any] | None = None,
) -> dict[str, Any]:
    """Full chat pipeline: embed → retrieve → prompt → answer.

    Returns a dict with the chat response shape::

        {
            "answer": str,
            "status": "OK",
            "citations": [...],
        }

    Raises
    ------
    OllamaUnavailable
        When the LLM call fails. The route translates this to a 503.
    InsufficientContextError
        When no chunks are retrieved. The route translates this to
        the spec fallback answer + empty citations.
    """
    chunks = await retrieve_chunks(
        question,
        embedder=embedder,
        chroma=chroma,
        top_k=top_k,
        meeting_id=meeting_id,
        speaker_label=speaker_label,
    )
    # Debug logging for the RAG pipeline — shows the user question,
    # meeting scope, retrieved chunk count/IDs, and similarity scores
    # so retrieval quality can be verified end-to-end.
    logger.info(
        "rag.answer_question.start",
        extra={
            "user_question": question,
            "meeting_id": meeting_id,
            "speaker_label": speaker_label,
            "top_k": top_k,
            "retrieved_chunk_count": len(chunks),
            "retrieved_chunk_ids": [
                c.get("chunk_id") for c, _ in chunks
            ],
            "similarity_scores": [
                round(c.get("score", 0.0), 4) for c, _ in chunks
            ],
        },
    )
    if not chunks:
        # Vector retrieval found nothing above the similarity threshold.
        # Before giving up with the dead fallback, try to ground the
        # answer in the meeting's OWN stored transcript + summary (available
        # when the chat is scoped to a meeting and/or speaker). This is what
        # lets questions such as "what did Speaker 01 say?" get a real
        # answer even though Chroma embeds chunk text but not the speaker
        # label, so a speaker-name query often scores below the threshold.
        if meeting_id:
            fallback = await _transcript_fallback_context(
                meeting_id, speaker_label=speaker_label, max_entries=24
            )
            if fallback:
                chunks = fallback
        if not chunks:
            raise InsufficientContextError("No relevant chunks retrieved")
    system_prompt, user_prompt = build_chat_prompt(
        question, chunks, history=history, speaker_label=speaker_label
    )
    # Debug logging for the prompt — shows the prompt size and a
    # preview so we can verify the context + question are present.
    logger.info(
        "rag.answer_question.prompt",
        extra={
            "prompt_size": len(user_prompt),
            "prompt_preview": user_prompt[:500],
        },
    )
    client = ollama or OllamaClient()
    t0 = time.monotonic()
    answer_text = await client.generate_text(
        prompt=user_prompt,
        system=system_prompt,
    )
    elapsed = time.monotonic() - t0
    logger.info(
        "rag.answer_question.llm_response",
        extra={
            "llm_response_time_s": round(elapsed, 3),
            "answer_preview": answer_text[:200] if answer_text else "",
        },
    )
    return {
        "answer": answer_text,
        "status": "OK",
        "citations": [_citation_from_chunk(c, t) for c, t in chunks],
    }


# ---------------------------------------------------------------------------
# Re-export
# ---------------------------------------------------------------------------

__all__ = [
    "InsufficientContextError",
    "build_chat_prompt",
    "retrieve_chunks",
    "answer_question",
]
