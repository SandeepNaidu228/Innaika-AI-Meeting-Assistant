"""Pydantic schemas for the chat request + response.

The chat endpoint (FR-13) is a RAG-grounded answer generator. The
response shape is::

    {
        "answer": str,
        "status": "OK",
        "citations": [
            {
                "meeting_id": str,
                "meeting_title": str,
                "chunk_id": str,
                "text": str,
                "source_type": "TRANSCRIPT" | "SUMMARY" |
                              "DECISION" | "ACTION_ITEM",
                "speaker_label": str | None,
                "start_time": float | None,
                "end_time": float | None,
                "score": float,
            }
        ]
    }    When no relevant chunks are retrieved, the route returns the same
    shape with a natural honest fallback
    (``"I couldn't find anything about that in this meeting."``) and
    ``citations = []``.

    The request may carry an optional ``history`` of prior turns so
    follow-up questions keep conversational context. Retrieval always
    re-runs against the latest ``question``.
"""


from typing import Literal

from pydantic import BaseModel, Field


class ChatTurn(BaseModel):
    """One prior exchange in the conversation (multi-turn support).

    ``role`` is restricted to ``"user"`` or ``"assistant"`` and
    ``content`` is length-bounded so untrusted client input cannot
    inject instructions into the LLM prompt (defense-in-depth on top
    of the grounding prompt itself).
    """

    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ChatRequest(BaseModel):
    # We allow empty strings here so the route layer can return a
    # clean 400 with the spec-mandated ``EMPTY_QUESTION`` code. The
    # pydantic min_length=1 would produce a 422 (validation error)
    # which is a different contract.
    question: str = Field(default="")
    meeting_id: str | None = None
    top_k: int = Field(default=5, ge=1, le=20)
    # Optional conversation history for multi-turn follow-ups.
    # Backward compatible: omitted by old clients → single-shot
    # behavior identical to before.
    history: list[ChatTurn] | None = None
    # Optional: restrict retrieval to a single speaker's transcript
    # chunks (e.g. "SPEAKER_00"). None = chat about the entire
    # meeting. The backend filters ChromaDB retrieval by this label.
    speaker_label: str | None = None


class ChatCitation(BaseModel):
    meeting_id: str | None
    meeting_title: str
    chunk_id: str | None
    text: str
    source_type: str | None
    speaker_label: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    score: float = 0.0


class ChatResponse(BaseModel):
    answer: str
    status: str = Field(default="OK", description="Always 'OK' on success; falls back to the spec answer + empty citations when no chunks are retrieved.")
    citations: list[ChatCitation] = Field(default_factory=list)
