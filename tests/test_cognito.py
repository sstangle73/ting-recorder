from __future__ import annotations

from datetime import UTC, datetime

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from ting_recorder import cognito
from ting_recorder.cognito import CognitoError, Srp, pad_hex, timestamp

from .fakes import API_KEY, USER_ID, FakeCognito


def test_pad_hex():
    assert pad_hex(0xF) == "0f"
    assert pad_hex(0x7F) == "7f"
    assert pad_hex(0x80) == "0080"
    assert pad_hex("abc") == "0abc"
    assert pad_hex("8abc") == "008abc"


def test_timestamp_has_no_leading_zero_day():
    assert timestamp(datetime(2026, 9, 7, 3, 4, 5, tzinfo=UTC)) == "Mon Sep 7 03:04:05 UTC 2026"
    assert timestamp(datetime(2026, 11, 22, 23, 0, 0, tzinfo=UTC)) == "Sun Nov 22 23:00:00 UTC 2026"


def test_fake_server_agrees_with_pycognito():
    """The fake Cognito is the yardstick for our client, so check it against the reference client first."""
    pytest.importorskip("pycognito")
    from pycognito.aws_srp import AWSSRP

    fake = FakeCognito()
    ref = AWSSRP(username=fake.username, password=fake.password, pool_id=cognito.POOL_ID,
                 client_id=cognito.CLIENT_ID, pool_region="us-east-1")
    status, init = fake.initiate({"AuthFlow": "USER_SRP_AUTH", "AuthParameters": ref.get_auth_params()})
    assert status == 200
    responses = ref.process_challenge(init["ChallengeParameters"], {"USERNAME": fake.username})
    status, reply = fake.respond({"ChallengeResponses": responses})
    assert status == 200, reply
    assert "AccessToken" in reply["AuthenticationResult"]


def test_our_srp_matches_pycognito_for_the_same_secret():
    pytest.importorskip("pycognito")
    from pycognito.aws_srp import AWSSRP

    fake = FakeCognito()
    ref = AWSSRP(username=fake.username, password=fake.password, pool_id=cognito.POOL_ID,
                 client_id=cognito.CLIENT_ID, pool_region="us-east-1")
    ours = Srp(cognito.POOL_ID, a=ref.small_a_value)
    assert ours.srp_a == ref.get_auth_params()["SRP_A"]
    _, init = fake.initiate({"AuthFlow": "USER_SRP_AUTH", "AuthParameters": {"USERNAME": fake.username,
                                                                              "SRP_A": ours.srp_a}})
    p = init["ChallengeParameters"]
    when = timestamp(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    key_ours = ours.key(p["USER_ID_FOR_SRP"], fake.password, p["SALT"], p["SRP_B"])
    key_ref = ref.get_password_authentication_key(p["USER_ID_FOR_SRP"], fake.password, int(p["SRP_B"], 16), p["SALT"])
    assert key_ours == key_ref
    assert ours.signature(key_ours, p["USER_ID_FOR_SRP"], p["SECRET_BLOCK"], when)


@pytest.fixture
async def server():
    fake = FakeCognito()
    app = web.Application()
    app.router.add_post("/", fake.handle)
    srv = TestServer(app)
    await srv.start_server()
    async with aiohttp.ClientSession() as session:
        yield fake, cognito.Client(session, str(srv.make_url("/")))
    await srv.close()


async def test_sign_in_and_refresh(server):
    fake, client = server
    ident = await client.sign_in(fake.username, fake.password)
    assert (ident.user_id, ident.api_key) == (USER_ID, API_KEY)
    assert ident.refresh_token
    assert "correct horse" not in repr(ident) and ident.api_key not in repr(ident)
    again = await client.refresh(ident.refresh_token)
    assert again.access_token != ident.access_token and again.refresh_token == ident.refresh_token


async def test_wrong_password_holds(server):
    fake, client = server
    with pytest.raises(CognitoError) as err:
        await client.sign_in(fake.username, "wrong")
    assert err.value.code == "NotAuthorizedException" and err.value.hold
    assert "wrong" not in str(err.value)


async def test_mfa_challenge_holds(server):
    fake, client = server
    fake.mfa = True
    with pytest.raises(CognitoError) as err:
        await client.sign_in(fake.username, fake.password)
    assert err.value.code == "challenge" and err.value.hold


async def test_throttle_and_5xx_are_transient(server):
    fake, client = server
    fake.fail_next = [(400, "TooManyRequestsException"), (503, "Whatever")]
    with pytest.raises(CognitoError) as e1:
        await client.sign_in(fake.username, fake.password)
    with pytest.raises(CognitoError) as e2:
        await client.sign_in(fake.username, fake.password)
    assert not e1.value.hold and e2.value.code == "http_5xx" and not e2.value.hold


async def test_refused_refresh_token_holds(server):
    _, client = server
    with pytest.raises(CognitoError) as err:
        await client.refresh("nope")
    assert err.value.hold
