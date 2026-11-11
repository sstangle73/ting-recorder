"""Optional sign-in for the web UI and API, as sensorpush-recorder does it.

With no token (no RECORDER_TOKEN and no token file) everything is open, for a recorder behind a proxy that already
limits who reaches it. With a token, every route except /health, /metrics, /static, /login and /manifest.json needs
`Authorization: Bearer <token>` or the session cookie that /login sets after the token is typed once.

Only those two prove anything. No other header is trusted, whatever it claims about where a request came from:
`Sec-Fetch-Site`, `Origin`, `Referer`, `X-Forwarded-For` and the like are set by the client, so any script can send
them (sensorpush-recorder's GHSA-j7mj-3739-5mg9 let `Sec-Fetch-Site: same-origin` skip its token).

The token file is read on every request, so a new token takes effect without a restart, and because a session is
signed with the token, a new token also ends every session made with the old one. `ting-recorder new-token` writes
one (owner-only) without showing it.
"""

from __future__ import annotations

import hashlib
import hmac
import os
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


def same(presented: str, token: str) -> bool:
    """A constant-time compare that also takes text that isn't ASCII (compare_digest raises on str that isn't)."""
    return hmac.compare_digest(presented.encode("utf-8", "surrogateescape"), token.encode("utf-8", "surrogateescape"))


def new_token() -> str:
    return secrets.token_hex(32)


def write_token(path: Path, token: str, replace: bool = False) -> None:
    """Write the token file, readable and writable by its owner only (0600).

    Refuses (FileExistsError) when one is there, unless `replace`: then the new file is made beside it and renamed
    over it, so a reader never sees a half-written token.
    """
    target = path.with_name(path.name + ".new") if replace else path
    if replace:
        target.unlink(missing_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    if replace:
        os.replace(target, path)


def _sign(token: str, expires: int) -> str:
    return hmac.new(token.encode(), f"session:{expires}".encode(), hashlib.sha256).hexdigest()


def make_session(token: str, now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_DAYS * 86400)
    return f"{expires}.{_sign(token, expires)}"


def valid_session(token: str, value: str | None, now: float | None = None) -> bool:
    if not value or "." not in value:
        return False
    expires_text, sig = value.split(".", 1)
    if not expires_text.isascii() or not expires_text.isdigit():
        return False
    expires = int(expires_text)
    return expires > (now or time.time()) and same(sig, _sign(token, expires))


def allowed(token: str, path: str, authorization: str | None, cookie: str | None) -> bool:
    if not token:
        return True
    if any(path == p or (p.endswith("/") and path.startswith(p)) for p in PUBLIC_PREFIXES):
        return True
    if authorization and authorization.startswith("Bearer "):
        return same(authorization[7:].strip(), token)
    return valid_session(token, cookie)
