"""Pydantic schemas for the FR-9 action item routes.

The ``ActionItem`` model (see :mod:`app.models`) stores the
extraction-time provenance (``owner_name_raw``, ``due_date_source``,
``confidence``, ``source_text``) plus the persistent state
(``status``). The Pydantic schemas project those columns into the
JSON API surface used by the frontend.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# The status enum is a plain string-literal union here so the API
# surface stays in lock-step with :class:`app.models.ActionItemStatus`.
ActionItemStatusLiteral = Literal["OPEN", "DONE", "CANCELLED"]
DueDateSourceLiteral = Literal["LLM", "NL_PARSER", "MANUAL"]


class ActionItemCreateRequest(BaseModel):
    """Body of ``POST /api/meetings/{id}/action-items`` (manual item)."""

    task: str = Field(..., min_length=1, max_length=4096)
    owner_name: str | None = Field(default=None, max_length=256)
    owner_id: str | None = Field(default=None, max_length=36)
    due_date_raw: str | None = Field(
        default=None,
        description=(
            "Free-form due-date text. Passed through the NL "
            "deadline parser; ISO dates, weekday names, and "
            "'in N days' are all supported."
        ),
    )
    due_date: datetime | None = Field(
        default=None,
        description="Explicit ISO date; takes precedence over ``due_date_raw``.",
    )


class ActionItemPatchRequest(BaseModel):
    """Body of ``PATCH /api/meetings/{id}/action-items/{item_id}``."""

    status: ActionItemStatusLiteral | None = None
    owner_id: str | None = None
    due_date: datetime | None = None
    task: str | None = Field(default=None, min_length=1, max_length=4096)


class ActionItemRead(BaseModel):
    """Read shape returned by GET/POST/PATCH endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    task: str
    owner_id: str | None = None
    owner_name_raw: str | None = None
    due_date: datetime | None = None
    due_date_source: DueDateSourceLiteral | None = None
    status: ActionItemStatusLiteral = "OPEN"
    confidence: float | None = None
    source_text: str | None = None
    created_at: datetime
    updated_at: datetime


class ActionItemListResponse(BaseModel):
    items: list[ActionItemRead] = []
    status: str = "OK"


# Keep the legacy names exported (the test suite + the deferred-stub
# route import ``ActionItemCreate`` and ``ActionItemRead``). The new
# ``ActionItemCreateRequest`` is a stricter superset of the old
# ``ActionItemCreate``.
class ActionItemCreate(ActionItemCreateRequest):
    pass
