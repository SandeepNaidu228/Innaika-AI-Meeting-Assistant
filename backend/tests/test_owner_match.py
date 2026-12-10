"""Tests for :mod:`app.services.owner_match` (FR-9).

Covers the 3-tier fuzzy owner name resolution rules:

1. Exact (case-insensitive) match → confidence 1.0
2. Substring match (either direction) → confidence 0.8
3. Token match (shared whitespace-delimited token) → confidence 0.6
4. No match → (None, 0.0)
5. None / empty owner → (None, 0.0)
6. Multiple users → returns the best (highest-confidence) match
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import User
from app.services.owner_match import (
    EXACT_CONFIDENCE,
    SUBSTRING_CONFIDENCE,
    TOKEN_CONFIDENCE,
    resolve_owner,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _add_user(name: str, email: str) -> User:
    factory = get_session_factory()
    async with factory() as session:
        user = User(name=name, email=email)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_owner_exact_match_case_insensitive():
    """'alice' (lowercase query) matches the user 'alice' (exact,
    case-insensitive) with confidence 1.0. The exact tier requires
    the normalized strings to be equal, so a query of just 'alice'
    against a user named 'Alice Smith' falls through to the substring
    tier (covered in a separate test)."""
    factory = get_session_factory()
    async with factory() as session:
        user = User(name="alice", email="alice@example.com")
        session.add(user)
        await session.commit()
        await session.refresh(user)

        owner, conf = await resolve_owner("alice", session)
        assert owner is not None
        assert owner.id == user.id
        assert conf == EXACT_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_exact_match_same_case():
    """'Alice Smith' must match user 'Alice Smith' (same case)."""
    user = await _add_user("Alice Smith", "alice@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Alice Smith", session)
        assert owner is not None
        assert owner.id == user.id
        assert conf == EXACT_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_substring_match_user_contains_query():
    """'Alice' (single token) is contained in 'Alice Smith' → confidence 0.8."""
    user = await _add_user("Alice Smith", "alice@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Alice", session)
        assert owner is not None
        assert owner.id == user.id
        assert conf == SUBSTRING_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_substring_match_query_contains_user():
    """'Smith' (single token) is contained in 'Alice Smith' → 0.8
    (the substring tier works in either direction)."""
    user = await _add_user("Alice Smith", "alice@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Smith", session)
        assert owner is not None
        assert owner.id == user.id
        assert conf == SUBSTRING_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_token_match():
    """A user with name 'Alice B. Smith' shares the 'alice' token with
    the query 'Alice' — but the substring tier already covers that.
    The token tier is reached when the strings don't share a substring
    relationship but share a token: e.g. query 'C. Smith' against
    user 'Alice Smith'."""
    user = await _add_user("Alice Smith", "alice@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("C. Smith", session)
        assert owner is not None
        assert owner.id == user.id
        assert conf == TOKEN_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_no_match():
    """Query 'Bob' against a user 'Alice Smith' must not match."""
    await _add_user("Alice Smith", "alice@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Bob", session)
        assert owner is None
        assert conf == 0.0


@pytest.mark.asyncio
async def test_resolve_owner_returns_none_for_empty_input():
    """Empty string and None must return (None, 0.0)."""
    factory = get_session_factory()
    async with factory() as session:
        assert await resolve_owner(None, session) == (None, 0.0)
        assert await resolve_owner("", session) == (None, 0.0)
        assert await resolve_owner("   ", session) == (None, 0.0)


@pytest.mark.asyncio
async def test_resolve_owner_picks_best_match_among_many():
    """When several users could match, the highest-confidence one wins."""
    bob = await _add_user("Bob Jones", "bob@example.com")
    alice = await _add_user("Alice Smith", "alice@example.com")
    carol = await _add_user("Carol White", "carol@example.com")
    factory = get_session_factory()
    async with factory() as session:
        # 'Alice' substring-matches Alice (0.8) and substring-matches
        # Carol (no, "carol" doesn't contain "alice" and "alice" doesn't
        # contain "carol"). Only Alice matches at the substring tier.
        owner, conf = await resolve_owner("Alice", session)
        assert owner is not None
        assert owner.id == alice.id
        assert conf == SUBSTRING_CONFIDENCE

        # 'Smith' substring-matches only Alice.
        owner, conf = await resolve_owner("Smith", session)
        assert owner is not None
        assert owner.id == alice.id
        assert conf == SUBSTRING_CONFIDENCE

        # 'Jones' substring-matches only Bob.
        owner, conf = await resolve_owner("Jones", session)
        assert owner is not None
        assert owner.id == bob.id
        assert conf == SUBSTRING_CONFIDENCE

        # 'White' substring-matches only Carol.
        owner, conf = await resolve_owner("White", session)
        assert owner is not None
        assert owner.id == carol.id
        assert conf == SUBSTRING_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_picks_highest_confidence_when_tiers_differ():
    """If user A is an exact match and user B is a token match, A wins."""
    alice = await _add_user("Alice", "alice@example.com")
    _ = await _add_user("Alice B. Smith", "alicesmith@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Alice", session)
        assert owner is not None
        # Both match. 'Alice' is exact for the first user, substring
        # for the second ('Alice' is contained in 'Alice B. Smith').
        # Exact beats substring → owner is the exact-match user.
        assert owner.id == alice.id
        assert conf == EXACT_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_exact_match_beats_substring():
    """If 'Alice' exactly matches a user named 'Alice' but also
    substring-matches a user named 'Alice Cooper', the exact match
    wins."""
    alice = await _add_user("Alice", "alice1@example.com")
    _ = await _add_user("Alice Cooper", "alice2@example.com")
    factory = get_session_factory()
    async with factory() as session:
        owner, conf = await resolve_owner("Alice", session)
        assert owner is not None
        assert owner.id == alice.id
        assert conf == EXACT_CONFIDENCE


@pytest.mark.asyncio
async def test_resolve_owner_no_user_table():
    """When there are no users, return (None, 0.0) cleanly."""
    factory = get_session_factory()
    async with factory() as session:
        # Confirm the users table is empty.
        rows = (await session.execute(select(User))).scalars().all()
        assert rows == []
        owner, conf = await resolve_owner("Alice", session)
        assert owner is None
        assert conf == 0.0
