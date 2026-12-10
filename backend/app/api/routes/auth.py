"""Admin authentication endpoints.

Public routes (no session required):

* ``POST /api/auth/login``  — validate credentials, set a signed session cookie
* ``POST /api/auth/logout``  — clear the session cookie
* ``GET  /api/auth/check``  — report whether the caller is authenticated

Credentials are read from the application settings (``ADMIN_USERNAME`` /
``ADMIN_PASSWORD`` environment variables) and compared in constant time.
The password is never logged and never sent to the frontend.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel

from app.config import get_settings
from app.security import SESSION_COOKIE_NAME, create_session_token, verify_session_token

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    authenticated: bool = True
    username: str


class AuthCheckResponse(BaseModel):
    authenticated: bool = False
    username: str | None = None


def _credentials_valid(username: str, password: str) -> bool:
    """Constant-time comparison against the configured admin credentials.

    The gate stays closed until an admin password is configured; an empty
    ``ADMIN_PASSWORD`` never authenticates, so a misconfigured setting fails
    closed instead of granting access.

    The username is matched case-insensitively (so ``admin`` and ``Admin``
    both authenticate), while the password remains case-sensitive.
    """
    settings = get_settings()
    if not settings.admin_password:
        return False
    user_ok = hmac.compare_digest(
        username.casefold(), settings.admin_username.casefold()
    )
    pass_ok = hmac.compare_digest(password, settings.admin_password)
    return user_ok and pass_ok


def _apply_session_cookie(response: Response, token: str, max_age: int) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
    )


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, response: Response) -> LoginResponse:
    settings = get_settings()
    if not _credentials_valid(payload.username, payload.password):
        # 401 (not 403) — the credential source itself is not authenticated.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_CREDENTIALS",
                "message": "Invalid username or password",
                "details": {},
            },
        )
    token = create_session_token(payload.username, settings.session_lifetime_seconds)
    _apply_session_cookie(response, token, settings.session_lifetime_seconds)
    return LoginResponse(authenticated=True, username=payload.username)


@router.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    settings = get_settings()
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path="/",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return {"ok": True}


@router.get("/check", response_model=AuthCheckResponse)
async def check(request: Request) -> AuthCheckResponse:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    username = verify_session_token(token) if token else None
    if username is not None:
        return AuthCheckResponse(authenticated=True, username=username)
    return AuthCheckResponse(authenticated=False, username=None)
