"""Tests for the admin authentication layer.

These exercise the public auth endpoints (``/api/auth/*``) and the
middleware that protects every other ``/api/*`` route. Functional tests use
the shared ``client`` fixture (pre-authenticated); these tests use
``unauth_client`` (no cookie) so they can observe the unauthenticated 401 path.
"""

import pytest

from app.config import get_settings
from app.security import SESSION_COOKIE_NAME


@pytest.mark.asyncio
async def test_login_success_sets_session_cookie(unauth_client):
    settings = get_settings()
    resp = await unauth_client.post(
        "/api/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["authenticated"] is True
    assert body["username"] == settings.admin_username
    # The login response must carry a fresh Set-Cookie for the session.
    assert SESSION_COOKIE_NAME in resp.headers.get("set-cookie", "").split(";")[0]
    # ...and the client must hold it so /check sees an authenticated caller.
    check = await unauth_client.get("/api/auth/check")
    assert check.json()["authenticated"] is True
    assert check.json()["username"] == settings.admin_username


@pytest.mark.asyncio
async def test_login_invalid_username(unauth_client):
    resp = await unauth_client.post(
        "/api/auth/login",
        json={"username": "nope", "password": "whatever"},
    )
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"]["code"] == "INVALID_CREDENTIALS"
    # No session cookie leaked on a failed login.
    set_cookie = resp.headers.get("set-cookie", "")
    assert SESSION_COOKIE_NAME not in set_cookie.split(";")[0]


@pytest.mark.asyncio
async def test_login_invalid_password(unauth_client):
    settings = get_settings()
    resp = await unauth_client.post(
        "/api/auth/login",
        json={"username": settings.admin_username, "password": "wrong"},
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"


@pytest.mark.asyncio
async def test_login_rejects_missing_credentials(unauth_client):
    resp = await unauth_client.post("/api/auth/login", json={})
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_check_unauthenticated(unauth_client):
    resp = await unauth_client.get("/api/auth/check")
    assert resp.status_code == 200
    body = resp.json()
    assert body["authenticated"] is False
    assert body["username"] is None


@pytest.mark.asyncio
async def test_protected_route_requires_auth(unauth_client):
    resp = await unauth_client.get("/api/meetings")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.asyncio
async def test_health_remains_public(unauth_client):
    # Health is intentionally exempt from the auth gate (docker healthcheck,
    # and the frontend probes it before logging in).
    resp = await unauth_client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_authenticated_client_can_reach_protected_routes(client):
    resp = await client.get("/api/meetings")
    assert resp.status_code == 200
    assert "items" in resp.json()


@pytest.mark.asyncio
async def test_logout_invalidates_session(unauth_client):
    settings = get_settings()
    await unauth_client.post(
        "/api/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert (await unauth_client.get("/api/auth/check")).json()["authenticated"] is True

    logout = await unauth_client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert SESSION_COOKIE_NAME in logout.headers.get("set-cookie", "").split(";")[0]

    # After logout the session is gone: check reports unauthenticated and the
    # middleware blocks protected routes again.
    assert (await unauth_client.get("/api/auth/check")).json()["authenticated"] is False
    assert (await unauth_client.get("/api/meetings")).status_code == 401


@pytest.mark.asyncio
async def test_tampered_session_token_is_rejected(unauth_client):
    # A hand-rafted, unsigned token must not authenticate.
    resp = await unauth_client.get(
        "/api/meetings",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}=not-a-valid-token"},
    )
    assert resp.status_code == 401
