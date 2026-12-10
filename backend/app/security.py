"""Session-token utilities for admin authentication.

Uses HMAC-SHA256 signed cookies (standard library only — no extra
dependencies). The token is ``base64url(payload).base64url(signature)``
where the payload embeds the username and an expiry timestamp. Verification
is constant-time via :func:`hmac.compare_digest`.

The token is opaque to the frontend: it never contains the password and is
only ever stored in an ``HttpOnly`` cookie, so it cannot be read or forged
from browser JavaScript.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Optional

from app.config import get_settings

#: Name of the session cookie. Kept here so the route, middleware and
#: frontend never disagree on the cookie name.
SESSION_COOKIE_NAME = "ama_session"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign(payload_b64: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def create_session_token(username: str, lifetime_seconds: Optional[int] = None) -> str:
    """Create a signed session token for ``username``."""
    settings = get_settings()
    if lifetime_seconds is None:
        lifetime_seconds = settings.session_lifetime_seconds
    now = int(time.time())
    payload = {"u": username, "iat": now, "exp": now + int(lifetime_seconds)}
    payload_b64 = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _sign(payload_b64, settings.secret_key)
    return f"{payload_b64}.{signature}"


def verify_session_token(token: Optional[str]) -> Optional[str]:
    """Return the username if ``token`` is valid and unexpired, else ``None``."""
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload_b64, signature = parts
    settings = get_settings()
    expected = _sign(payload_b64, settings.secret_key)
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_unb64(payload_b64))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or time.time() > float(exp):
        return None
    username = payload.get("u")
    if not isinstance(username, str) or not username:
        return None
    return username
