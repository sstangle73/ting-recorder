"""Who signs in, when, and how often.

The Ting account is the owner's phone-app account: a burst of refused sign-ins could lock the owner out of the app.
So:

- One sign-in at a time; callers waiting share its result.
- A refused password, an MFA challenge or an unknown 4xx HOLDs for `hold_seconds` (6 h): no attempt until then,
  unless the credentials files change (checked every minute), which lifts the hold at once.
- Throttling, 5xx and network errors BACK OFF: 30 s doubling to 15 min, with jitter.
- At most `max_per_hour` sign-ins an hour, refreshes included.
- When the hub or the API refuses the identity in use, renew it with the refresh token first, the password only if
  Cognito refuses the refresh token.
- Nothing is written to disk. Logs carry the user id and error codes, never the e-mail, password or a token.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

from .cognito import CognitoError, Identity

log = logging.getLogger(__name__)

NO_IDENTITY, OK, BACKOFF, HOLD = "no_identity", "ok", "backoff", "hold"
BACKOFF_MIN, BACKOFF_MAX = 30.0, 900.0


class Unavailable(Exception):
    """No identity now; `retry_in` seconds is a hint."""

    def __init__(self, reason: str, retry_in: float) -> None:
        when = "when the credentials files change" if retry_in == float("inf") else f"in {retry_in:.0f} s"
        super().__init__(f"{reason}; retry {when}")
        self.reason = reason
        self.retry_in = retry_in


class Credentials:
    """The e-mail and password files in the secrets directory, read on demand."""

    def __init__(self, directory: Path) -> None:
        self.email_path = directory / "email"
        self.password_path = directory / "password"

    def read(self) -> tuple[str, str]:
        email = self.email_path.read_bytes().decode("utf-8").strip()
        password = self.password_path.read_bytes().decode("utf-8").strip()
        if not email or not password:
            raise OSError("the e-mail or password file is empty")
        return email, password

    def fingerprint(self) -> str | None:
        try:
            digest = hashlib.sha256()
            for path in (self.email_path, self.password_path):
                digest.update(path.read_bytes())
                digest.update(b"\0")
            return digest.hexdigest()
        except OSError:
            return None


SignIn = Callable[[str, str], Awaitable[Identity]]
Refresh = Callable[[str], Awaitable[Identity]]


class IdentityManager:
    def __init__(
        self,
        credentials: Credentials,
        sign_in: SignIn,
        refresh: Refresh,
        *,
        hold_seconds: float = 6 * 3600,
        max_per_hour: int = 6,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.credentials = credentials
        self._sign_in = sign_in
        self._refresh = refresh
        self.hold_seconds = hold_seconds
        self.max_per_hour = max_per_hour
        self.monotonic = monotonic
        self.state = NO_IDENTITY
        self.current: Identity | None = None
        self.last_error: str | None = None
        self.signins: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._recent: deque[float] = deque()
        self._hold_until = 0.0
        self._retry_at = 0.0
        self._backoff = 0.0
        self._fingerprint = credentials.fingerprint()

    def _count(self, key: str) -> None:
        self.signins[key] = self.signins.get(key, 0) + 1

    async def get(self, refused: Identity | None = None) -> Identity:
        """The identity in use; renew it first when `refused` is the one the caller was refused with."""
        async with self._lock:
            if self.current is not None and self.current is not refused:
                return self.current
            now = self.monotonic()
            if self.state == HOLD and now < self._hold_until:
                raise Unavailable(f"sign-in held ({self.last_error})", self._hold_until - now)
            if self.state == BACKOFF and now < self._retry_at:
                raise Unavailable("sign-in backing off", self._retry_at - now)
            while self._recent and now - self._recent[0] >= 3600:
                self._recent.popleft()
            if len(self._recent) >= self.max_per_hour:
                wait = 3600 - (now - self._recent[0])
                log.warning("sign-in limit of %d an hour reached; next in %.0f s", self.max_per_hour, wait)
                raise Unavailable("sign-in rate limit", wait)
            token = (refused or self.current).refresh_token if (refused or self.current) else None
            if refused is not None and token:
                identity = await self._try_refresh(token)
                if identity is not None:
                    return self._ok(identity, "refresh")
            return self._ok(await self._password(), "password")

    async def wait(self, seconds: float) -> None:
        """Sleep up to `seconds`, or until the sign-in state changes."""
        event = self._changed
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), max(0.0, seconds))

    def check_credentials(self) -> bool:
        """Notice rewritten credentials files and lift a hold. True if they changed."""
        fp = self.credentials.fingerprint()
        if fp == self._fingerprint:
            return False
        self._fingerprint = fp
        if fp is not None:
            log.info("credentials files changed")
            if self.state in (HOLD, BACKOFF):
                self.state, self._hold_until, self._retry_at = NO_IDENTITY, 0.0, 0.0
                self.current = None
                self._notify()
        return True

    async def watch(self, stop: asyncio.Event, every: float = 60.0) -> None:
        while not stop.is_set():
            self.check_credentials()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), every)

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _ok(self, identity: Identity, how: str) -> Identity:
        self._recent.append(self.monotonic())
        self._count(f"{how}_ok")
        if self.state != OK:
            log.info("signed in (%s) as user %s", how, identity.user_id)
        self.state, self.current, self.last_error, self._backoff = OK, identity, None, 0.0
        self._notify()
        return identity

    async def _try_refresh(self, token: str) -> Identity | None:
        try:
            return await self._refresh(token)
        except Exception as raised:  # noqa: BLE001 - anything unexpected is a reply we don't understand
            err = raised if isinstance(raised, CognitoError) else CognitoError(type(raised).__name__, "bad_reply")
        if err.hold:
            self._count("refresh_refused")
            log.warning("refresh token refused (%s); signing in with the password", err.code)
            return None
        self._count("refresh_error")
        self._back_off(err)
        raise Unavailable("sign-in backing off", self._retry_at - self.monotonic())

    async def _password(self) -> Identity:
        now = self.monotonic()
        try:
            email, password = self.credentials.read()
        except (OSError, UnicodeDecodeError) as err:
            self.state, self._hold_until = HOLD, float("inf")
            self.last_error = "credentials unreadable" if isinstance(err, OSError) else "credentials not UTF-8"
            self._fingerprint = self.credentials.fingerprint()
            log.error("cannot read the credentials files (%s); waiting for them to change", self.last_error)
            raise Unavailable(self.last_error, 60) from None
        read_from = self.credentials.fingerprint()
        try:
            return await self._sign_in(email, password)
        except Exception as raised:  # noqa: BLE001
            err = raised if isinstance(raised, CognitoError) else CognitoError(type(raised).__name__, "bad_reply")
        self.current = None
        if err.hold:
            self._count("password_refused")
            self.state, self._hold_until, self.last_error = HOLD, now + self.hold_seconds, err.code
            self._fingerprint = read_from
            log.error("sign-in refused (%s): holding %.0f h; rewrite the credentials to retry now",
                      err.code, self.hold_seconds / 3600)
            raise Unavailable("sign-in held after a refusal", self.hold_seconds)
        self._count("password_error")
        self._back_off(err)
        raise Unavailable("sign-in backing off", self._retry_at - now)

    def _back_off(self, err: CognitoError) -> None:
        self._backoff = min(BACKOFF_MAX, max(BACKOFF_MIN, self._backoff * 2))
        delay = self._backoff * random.uniform(0.8, 1.2)
        self.state, self._retry_at, self.last_error = BACKOFF, self.monotonic() + delay, err.code
        log.warning("sign-in failed (%s); next try in %.0f s", err.code, delay)
