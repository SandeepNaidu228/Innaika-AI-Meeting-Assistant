"""Authentication middleware.

A raw (ASGI) middleware is used deliberately instead of
``BaseHTTPMiddleware``: the meeting-audio endpoint streams with
``StreamingResponse`` + HTTP 206 range requests, and ``BaseHTTPMiddleware``
buffers the response body which would break progressive playback. A raw ASGI
middleware only inspects the request cookie (never the body) and lets the
response stream through untouched.
"""

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from app.security import SESSION_COOKIE_NAME, verify_session_token

__all__ = ["AuthMiddleware"]


def _is_public_path(path: str) -> bool:
    # Auth endpoints (login/logout/check) and the health probe must remain
    # reachable without a session. FastAPI auto-docs and the JSON API root
    # expose no meeting data, so they stay open too.
    if path.startswith("/api/auth"):
        return True
    if path.startswith("/api/health"):
        return True
    return path in {"/", "/docs", "/openapi.json", "/redoc"}


class AuthMiddleware:
    """Require a valid session cookie for every protected ``/api/*`` route.

    CORS is added *outside* this middleware (see ``create_app``) so that it
    can attach access-control headers to the 401 responses this middleware
    produces for cross-origin clients.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        method = scope["method"]
        # Preflight and public endpoints are never blocked.
        if method == "OPTIONS" or _is_public_path(path) or not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return
        # Only the cookie is read — the request body is left untouched for the
        # downstream handler (important for uploads / streaming audio).
        request = Request(scope, receive=receive)
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = verify_session_token(token) if token else None
        if username is None:
            response = JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "code": "UNAUTHORIZED",
                        "message": "Authentication required",
                        "details": {},
                    }
                },
            )
            await response(scope, receive, send)
            return
        # Expose the authenticated identity to downstream handlers (optional
        # convenience; the middleware itself is the security boundary).
        scope["app_user"] = {"username": username}
        await self.app(scope, receive, send)
