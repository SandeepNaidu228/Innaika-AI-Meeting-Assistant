"""Pydantic schemas for the LLM-generated meeting summary (FR-8).

The ``Summary`` table stores the list fields (``key_points``,
``decisions``, ``risks``, ``next_steps``) as JSON-encoded text in
SQLite and as ``JSONB`` on Postgres. The Pydantic schema decodes them
on read so the API surface always returns ``list[str]``.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict


def _decode_json_list(v: Any) -> list[str] | None:
    """Decode a list-shaped field that may arrive as:
    - a Python list (already deserialized, e.g. from a test stub)
    - a JSON string (production: model returns a JSON-encoded blob)
    - ``None`` (no value yet)
    Anything else is returned unchanged so the field validator surfaces
    a clean error rather than silently swallowing a malformed value.
    """
    if v is None:
        return None
    if isinstance(v, list):
        # Best-effort cast to a list of str.
        return [str(item) for item in v]
    if isinstance(v, str):
        text = v.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return [v]  # Not valid JSON; pass through as a single item.
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
        if isinstance(parsed, str):
            return [parsed]
        # Anything else: return as-is, the validator will reject the type.
        return [str(parsed)]
    return v  # pragma: no cover - pydantic will reject the type


JsonList = Annotated[list[str] | None, BeforeValidator(_decode_json_list)]


class SummaryRead(BaseModel):
    """The FR-8 read shape returned by ``GET /api/meetings/{id}/summary``.

    The ``status`` and ``message`` fields are kept for backward
    compatibility with the Phase 1 deferred-stub shape. When a
    real ``Summary`` row exists, ``status`` is set to ``"OK"`` and
    ``message`` is null.
    """

    model_config = ConfigDict(from_attributes=True)

    meeting_id: str
    status: str = "OK"
    message: str | None = None
    executive_summary: str | None = None
    key_points: JsonList = None
    decisions: JsonList = None
    risks: JsonList = None
    next_steps: JsonList = None
    model: str | None = None
    generated_at: datetime | None = None
    needs_manual_review: bool | None = None
