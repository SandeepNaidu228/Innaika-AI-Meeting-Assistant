"""FR-13: RAG chat HTTP surface (Phase 7 + Phase 8 polish).

Endpoint
--------
- ``POST /api/chat`` — body ``{question, meeting_id?, top_k=5}``

Pipeline
--------
1. Probe Ollama (2 s timeout). If down → 503 ``OLLAMA_UNAVAILABLE``.
2. Embed the question with the same ``Embedder`` used for indexing.
3. Query ChromaDB collection ``meetings`` for top_k chunks
   (filtered by ``meeting_id`` when provided).
4. If the retrieval returned no chunks above the similarity
   threshold → 200 with the natural fallback answer
   (``"I couldn't find anything about that in this meeting."``)
   and empty citations.
5. Build a context block with each chunk prefixed by
   ``[Meeting: {title} @ {start:.1f}s-{end:.1f}s · {speaker}]``.
6. Call ``OllamaClient.generate_text`` with a system prompt that
   instructs the LLM to ground itself in the context and cite the
   meeting + timestamp it used. (Spec §4 FR-13.)
7. Return 200 with the answer + the per-chunk citations.

Error paths
-----------
- 400 ``EMPTY_QUESTION`` when the question is empty.
- 503 ``OLLAMA_UNAVAILABLE`` when the Ollama probe (or the actual
  call) fails.
- 200 with the fallback answer when the ChromaDB query raises
  (transient ChromaDB error) — the chat route now catches any
  exception from ``answer_question`` and returns the fallback
  (Phase 8 polish, N5). Parity with the search route's "chroma
  down → ILIKE" fallback.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_db
from app.schemas.chat import ChatCitation, ChatRequest, ChatResponse
from app.services.embeddings import Embedder
from app.services.llm import OllamaUnavailable, get_llm_client
from app.services.rag import (
    InsufficientContextError,
    answer_question,
)

logger = logging.getLogger("ama.routes.chat")

router = APIRouter(prefix="/api/chat", tags=["chat"])


# The fallback answer returned when nothing relevant is retrieved.
# Kept natural and honest (never a confident guess); the API shape
# (200 + ``status: OK`` + empty citations) is unchanged.
_FALLBACK_ANSWER = "I couldn't find anything about that in this meeting."

# Upper bound on conversation turns sent to the LLM per request.
# Older turns are dropped so prompt size stays bounded; retrieval
# always re-runs against the current question regardless.
_MAX_HISTORY_TURNS = 8


@router.post("", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    session: AsyncSession = Depends(get_db),  # noqa: ARG001 - reserved
) -> ChatResponse:
    if not payload.question or not payload.question.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "EMPTY_QUESTION",
                "message": "Field 'question' must not be empty",
                "details": {},
            },
        )

    # Probe Ollama up front so a clear 503 surfaces immediately. We
    # do this before the embedding work so a downstream Ollama call
    # that races the connection dropping is a separate concern.
    ollama = get_llm_client()
    if not await ollama.is_available():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "OLLAMA_UNAVAILABLE",
                "message": "LLM is not reachable. Try again later.",
                "details": {
                    "provider": get_settings().llm_provider,
                    "base_url": ollama.base_url,
                },
            },
        )

    embedder = Embedder()
    try:
        result = await answer_question(
            payload.question,
            meeting_id=payload.meeting_id,
            speaker_label=payload.speaker_label,
            top_k=payload.top_k,
            embedder=embedder,
            ollama=ollama,
            # Multi-turn support: pass the most recent turns only.
            # Backward compatible — when the client sends no history
            # this is ``None`` and behavior is unchanged.
            history=(
                (payload.history or [])[-_MAX_HISTORY_TURNS:]
                if payload.history
                else None
            ),
        )
    except InsufficientContextError:
        return ChatResponse(answer=_FALLBACK_ANSWER, status="OK", citations=[])
    except OllamaUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "OLLAMA_UNAVAILABLE",
                "message": "LLM is not reachable.",
                "details": {
                    "error": str(exc),
                    "provider": get_settings().llm_provider,
                },
            },
        ) from exc
    except Exception as exc:  # noqa: BLE001
        # Phase 8 polish (N5): catch any other exception raised by
        # the retrieval / LLM / pipeline path. A transient ChromaDB
        # error (network drop, disk full, malformed query) would
        # otherwise propagate to a generic 500. The fallback is
        # the natural honest fallback string + empty citations, so
        # the user sees a clean "I couldn't find anything about that…"
        # rather than a 500. Parity with the search route's
        # ILIKE fallback when ChromaDB is down.
        logger.warning(
            "chat.fallback_on_unexpected_error",
            extra={
                "error": f"{exc.__class__.__name__}: {exc}",
            },
        )
        return ChatResponse(answer=_FALLBACK_ANSWER, status="OK", citations=[])

    citations: list[ChatCitation] = [
        ChatCitation(**c) for c in result.get("citations", [])
    ]
    return ChatResponse(
        answer=result.get("answer", ""),
        status="OK",
        citations=citations,
    )
