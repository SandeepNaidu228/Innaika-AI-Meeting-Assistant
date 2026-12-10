"""FR-12: Meeting search HTTP surface (Phase 7, ChromaDB-backed).

Endpoint
--------
- ``GET /api/search?q=...&limit=10&meeting_id?``

Behavior
--------
- Tries ChromaDB first. If ChromaDB is unavailable (the ``ping()``
  probe fails), falls back to the Phase 1 PostgreSQL ``ILIKE``
  search. Both paths return the same ``SearchResponse`` shape (see
  ``schemas/search.py``).
- Only ``READY`` meetings are searchable.
- Empty query (``q``) → 400 ``BAD_REQUEST`` (per spec §4 FR-12).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.schemas.search import SearchResponse
from app.services.search import search_meetings

logger = logging.getLogger("ama.routes.search")

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("", response_model=SearchResponse)
async def search(
    q: str = Query(default=""),
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    meeting_id: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> SearchResponse:
    if not q.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "EMPTY_QUERY",
                "message": "Query parameter 'q' must not be empty",
                "details": {},
            },
        )
    return await search_meetings(
        session,
        q,
        limit=limit,
        offset=offset,
        meeting_id=meeting_id,
    )
