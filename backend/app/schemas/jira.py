"""Pydantic schemas for the FR-10 Jira routes."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class JiraLinkRead(BaseModel):
    """Read shape returned by ``GET /api/meetings/{id}/jira/links``."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    meeting_id: str
    action_item_id: str
    jira_key: str
    jira_url: str
    created_at: datetime
    error_message: str | None = None
