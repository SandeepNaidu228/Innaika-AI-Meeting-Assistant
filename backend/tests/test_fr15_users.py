"""Tests for FR-15: Users CRUD endpoints.

Covers the full lifecycle:
- POST 201 create
- POST 409 duplicate email
- POST 400 missing name/email (handled by Pydantic 422)
- GET list
- GET 200
- GET 404
- PATCH 200
- PATCH 409 email conflict
- PATCH 404
- DELETE 204
- DELETE 404
"""

import pytest
from sqlalchemy import select

from app.db import get_session_factory
from app.models import User, UserRole


async def _create(client, name: str, email: str, role: str = "MEMBER") -> dict:
    response = await client.post(
        "/api/users", json={"name": name, "email": email, "role": role}
    )
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.asyncio
async def test_fr15_create_user_201(client):
    body = await _create(client, "Alice", "alice@example.com")
    assert body["name"] == "Alice"
    assert body["email"] == "alice@example.com"
    assert body["role"] == "MEMBER"
    assert "id" in body
    assert "created_at" in body


@pytest.mark.asyncio
async def test_fr15_create_user_default_role_is_member(client):
    body = await _create(client, "Bob", "bob@example.com")
    assert body["role"] == "MEMBER"


@pytest.mark.asyncio
async def test_fr15_create_user_explicit_role(client):
    body = await _create(client, "Carol", "carol@example.com", role="ADMIN")
    assert body["role"] == "ADMIN"


@pytest.mark.asyncio
async def test_fr15_create_user_409_on_duplicate_email(client):
    await _create(client, "Dup1", "dup@example.com")
    response = await client.post(
        "/api/users", json={"name": "Dup2", "email": "dup@example.com"}
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error"]["code"] == "USER_EMAIL_CONFLICT"


@pytest.mark.asyncio
async def test_fr15_create_user_email_is_normalized_lowercase(client):
    body = await _create(client, "Mixed", "MixedCase@Example.COM")
    # Email stored in lowercase.
    assert body["email"] == "mixedcase@example.com"


@pytest.mark.asyncio
async def test_fr15_create_user_missing_name_returns_422(client):
    response = await client.post("/api/users", json={"email": "noname@example.com"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_fr15_create_user_missing_email_returns_422(client):
    response = await client.post("/api/users", json={"name": "X"})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_fr15_list_users_paginated(client):
    await _create(client, "L1", "l1@example.com")
    await _create(client, "L2", "l2@example.com")
    await _create(client, "L3", "l3@example.com")
    response = await client.get("/api/users?limit=2&offset=0")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["limit"] == 2
    assert body["offset"] == 0


@pytest.mark.asyncio
async def test_fr15_get_user_200(client):
    created = await _create(client, "Get", "get@example.com")
    response = await client.get(f"/api/users/{created['id']}")
    assert response.status_code == 200
    assert response.json()["email"] == "get@example.com"


@pytest.mark.asyncio
async def test_fr15_get_user_404(client):
    response = await client.get("/api/users/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "USER_NOT_FOUND"


@pytest.mark.asyncio
async def test_fr15_patch_user_200(client):
    created = await _create(client, "Old", "old@example.com")
    response = await client.patch(
        f"/api/users/{created['id']}",
        json={"name": "New Name"},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "New Name"
    assert response.json()["email"] == "old@example.com"


@pytest.mark.asyncio
async def test_fr15_patch_user_role(client):
    created = await _create(client, "Manager", "mgr@example.com")
    response = await client.patch(
        f"/api/users/{created['id']}",
        json={"role": "MANAGER"},
    )
    assert response.status_code == 200
    assert response.json()["role"] == "MANAGER"


@pytest.mark.asyncio
async def test_fr15_patch_user_email_409_conflict(client):
    await _create(client, "A", "a@example.com")
    b = await _create(client, "B", "b@example.com")
    response = await client.patch(
        f"/api/users/{b['id']}", json={"email": "a@example.com"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "USER_EMAIL_CONFLICT"


@pytest.mark.asyncio
async def test_fr15_patch_user_404(client):
    response = await client.patch(
        "/api/users/00000000-0000-0000-0000-000000000000",
        json={"name": "X"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr15_delete_user_204(client):
    created = await _create(client, "Del", "del@example.com")
    response = await client.delete(f"/api/users/{created['id']}")
    assert response.status_code == 204
    # Verify gone.
    response = await client.get(f"/api/users/{created['id']}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr15_delete_user_404(client):
    response = await client.delete("/api/users/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_fr15_persists_to_database(client):
    """Sanity check that the API row reaches the database (not just the response)."""
    body = await _create(client, "Persisted", "p@example.com")
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.execute(select(User).where(User.id == body["id"]))
        ).scalar_one()
        assert row.name == "Persisted"
        assert row.email == "p@example.com"
        assert row.role == UserRole.MEMBER
