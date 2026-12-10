"""Fuzzy owner-name resolution against the ``User`` table (FR-9).

Public surface
--------------
:func:`resolve_owner(owner_name, session) -> tuple[User | None, float]`

The action item extractor calls this helper to map the
``owner_name`` string returned by the LLM (e.g. "Alice" or
"Alice Smith") to a row in the ``users`` table. The match is
intentionally simple — three tiers of case-insensitive comparison —
because the LLM-extracted name is short, often a single first name
or a first+last pair, and the goal is "best-effort" routing of the
per-assignee email (see :mod:`app.services.notifications`).

Tiers
-----
1. **Exact (case-insensitive) match** — confidence ``1.0``.
2. **Substring match** — ``User.name`` contains ``owner_name`` or
   vice versa → confidence ``0.8``.
3. **Token match** — at least one whitespace-delimited token of
   ``owner_name`` matches a token of ``User.name`` →
   confidence ``0.6``.

If no tier matches, the function returns ``(None, 0.0)``.

Notes
-----
* The function does NOT depend on the LLM client and has no
  third-party dependencies. It uses the stdlib only.
* The implementation is synchronous; the session is an
  ``AsyncSession`` but the actual DB query is awaited.
* Ties are broken by ``User.id`` for determinism (the test
  asserting "best match" picks the lower id).
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from sqlalchemy import select

from app.models import User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = logging.getLogger("ama.services.owner_match")


# Confidence values for the 3 tiers (also exported for tests).
EXACT_CONFIDENCE = 1.0
SUBSTRING_CONFIDENCE = 0.8
TOKEN_CONFIDENCE = 0.6


def _normalize(text: str | None) -> str:
    """Lowercase, collapse whitespace, strip. Returns ``""`` for None."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.strip().lower())


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"\s+", text) if t}


def _tier_confidence(owner_norm: str, user_name: str) -> float:
    """Return the confidence for ``owner_norm`` vs ``user_name``.

    Returns ``0.0`` if no tier matches. The tiers are applied in
    priority order: exact > substring > token.
    """
    if not owner_norm or not user_name:
        return 0.0
    user_norm = _normalize(user_name)
    if not user_norm:
        return 0.0

    # Tier 1 — exact match (case-insensitive, whitespace-collapsed).
    if owner_norm == user_norm:
        return EXACT_CONFIDENCE

    # Tier 2 — substring either way.
    if owner_norm in user_norm or user_norm in owner_norm:
        return SUBSTRING_CONFIDENCE

    # Tier 3 — at least one shared whitespace-delimited token.
    owner_tokens = _tokens(owner_norm)
    user_tokens = _tokens(user_norm)
    if owner_tokens and user_tokens and (owner_tokens & user_tokens):
        return TOKEN_CONFIDENCE

    return 0.0


async def resolve_owner(
    owner_name: str | None,
    session: AsyncSession,
) -> tuple[User | None, float]:
    """Resolve ``owner_name`` to the best-matching :class:`User`.

    Parameters
    ----------
    owner_name:
        The LLM-extracted owner string. ``None`` or empty → returns
        ``(None, 0.0)`` immediately.
    session:
        The async SQLAlchemy session used to load the user rows.

    Returns
    -------
    tuple[User | None, float]
        The best-matching :class:`User` and the confidence score.
        ``(None, 0.0)`` if no match is found.
    """
    norm = _normalize(owner_name)
    if not norm:
        return None, 0.0

    # Load all users. The ``users`` table is expected to be small
    # (the spec calls for an authoritative list of people who can
    # be assigned action items + receive notifications). A real
    # production system would index by lower(name) or pre-filter
    # with a LIKE; the spec uses the small-table assumption.
    rows = (await session.execute(select(User).order_by(User.id))).scalars().all()

    best: User | None = None
    best_conf: float = 0.0
    for user in rows:
        conf = _tier_confidence(norm, user.name)
        if conf > best_conf:
            best = user
            best_conf = conf
            if conf >= EXACT_CONFIDENCE:
                # Best possible match — short-circuit.
                break

    if best is None:
        return None, 0.0
    return best, best_conf
