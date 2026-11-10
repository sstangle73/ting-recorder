from __future__ import annotations

import pytest

from ting_recorder.cognito import CognitoError, Identity
from ting_recorder.identity import BACKOFF, HOLD, OK, Credentials, IdentityManager, Unavailable


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def creds(tmp_path, password="pw"):
    (tmp_path / "email").write_text("owner@example.com\n")
    (tmp_path / "password").write_text(password + "\n")
    return Credentials(tmp_path)


def make(tmp_path, sign_in, refresh=None, **kw):
    clock = Clock()

    async def no_refresh(_token):
        raise CognitoError("refused", "NotAuthorizedException")

    return IdentityManager(creds(tmp_path), sign_in, refresh or no_refresh, monotonic=clock, **kw), clock


def ident(n=1, refresh="r1"):
    return Identity(f"user{n}", "key", f"access{n}", refresh)


async def test_signs_in_once_and_reuses(tmp_path):
    calls = []

    async def sign_in(email, password):
        calls.append((email, password))
        return ident()

    m, _ = make(tmp_path, sign_in)
    a = await m.get()
    b = await m.get()
    assert a is b and calls == [("owner@example.com", "pw")] and m.state == OK


async def test_refused_password_holds_until_credentials_change(tmp_path):
    calls = []

    async def sign_in(email, password):
        calls.append(password)
        if password == "pw":
            raise CognitoError("no", "NotAuthorizedException")
        return ident()

    m, clock = make(tmp_path, sign_in)
    with pytest.raises(Unavailable):
        await m.get()
    assert m.state == HOLD
    clock.t += 3600
    with pytest.raises(Unavailable):
        await m.get()
    assert calls == ["pw"]  # no second try during the hold
    (tmp_path / "password").write_text("new-pw")
    assert m.check_credentials()
    assert (await m.get()).user_id == "user1"
    assert calls == ["pw", "new-pw"]


async def test_hold_ends_after_six_hours(tmp_path):
    n = []

    async def sign_in(email, password):
        n.append(1)
        if len(n) == 1:
            raise CognitoError("no", "NotAuthorizedException")
        return ident()

    m, clock = make(tmp_path, sign_in)
    with pytest.raises(Unavailable):
        await m.get()
    clock.t += 6 * 3600 + 1
    assert await m.get()


async def test_transient_errors_back_off(tmp_path):
    async def sign_in(email, password):
        raise CognitoError("busy", "http_5xx")

    m, clock = make(tmp_path, sign_in)
    with pytest.raises(Unavailable) as err:
        await m.get()
    assert m.state == BACKOFF and 20 <= err.value.retry_in <= 40
    with pytest.raises(Unavailable, match="backing off"):
        await m.get()


async def test_rate_limit(tmp_path):
    async def sign_in(email, password):
        return ident()

    m, clock = make(tmp_path, sign_in, max_per_hour=2)
    first = await m.get()
    second = await m.get(refused=first)  # no refresh accepted: password again
    with pytest.raises(Unavailable, match="rate limit"):
        await m.get(refused=second)
    clock.t += 3601
    assert await m.get(refused=second)


async def test_refused_identity_renews_with_refresh_first(tmp_path):
    pw_calls, refreshed = [], []

    async def sign_in(email, password):
        pw_calls.append(1)
        return ident(1)

    async def refresh(token):
        refreshed.append(token)
        return ident(2)

    m, _ = make(tmp_path, sign_in, refresh)
    first = await m.get()
    second = await m.get(refused=first)
    assert second.user_id == "user2" and refreshed == ["r1"] and pw_calls == [1]


async def test_unreadable_credentials_hold(tmp_path):
    async def sign_in(email, password):
        raise AssertionError("must not be called")

    m = IdentityManager(Credentials(tmp_path / "missing"), sign_in, sign_in)
    with pytest.raises(Unavailable, match="unreadable"):
        await m.get()
    assert m.state == HOLD
