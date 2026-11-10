"""Optional sign-in for the web UI and API, as sensorpush-recorder does it.

With no token (no RECORDER_TOKEN and no token file) everything is open, for a recorder behind a proxy that already
limits who reaches it. With a token, every route except /health, /metrics, /static and /login needs
`Authorization: Bearer <token>` or the session cookie that /login sets after the token is typed once.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path

COOKIE = "ting_session"
SESSION_DAYS = 90
PUBLIC_PREFIXES = ("/health", "/metrics", "/static/", "/login", "/manifest.json")


def resolve_token(env_token: str, token_file: Path) -> str:
    if env_token:
        return env_token
    try:
        return token_file.read_text().strip()
    except OSError:
        return ""


def _sign(token: str, expires: int) -> str:
    return hmac.new(token.encode(), f"session:{expires}".encode(), hashlib.sha256).hexdigest()


def make_session(token: str, now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_DAYS * 86400)
    return f"{expires}.{_sign(token, expires)}"


def valid_session(token: str, value: str | None, now: float | None = None) -> bool:
    if not value or "." not in value:
        return False
    expires_text, sig = value.split(".", 1)
    try:
        expires = int(expires_text)
    except ValueError:
        return False
    return expires > (now or time.time()) and hmac.compare_digest(sig, _sign(token, expires))


def allowed(token: str, path: str, authorization: str | None, cookie: str | None) -> bool:
    if not token:
        return True
    if any(path == p or (p.endswith("/") and path.startswith(p)) for p in PUBLIC_PREFIXES):
        return True
    if authorization and authorization.startswith("Bearer "):
        return secrets.compare_digest(authorization[7:].strip(), token)
    return valid_session(token, cookie)
