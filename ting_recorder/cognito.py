"""Sign-in to the Ting user pool (AWS Cognito), the way the Ting phone app does.

Whisker Labs publishes no API. The pool and app-client ids are the app's own, public ones. The flow:

1. InitiateAuth, AuthFlow USER_SRP_AUTH: USERNAME and SRP_A.
2. RespondToAuthChallenge PASSWORD_VERIFIER: an HMAC over the server's SECRET_BLOCK, keyed with the SRP session key.
   The password itself is never sent: SRP-6a proves we know it.
3. GetUser with the access token: the attributes custom:user_id and custom:api_key, which are all the data hub and the
   REST API need.

REFRESH_TOKEN_AUTH renews the access token without the password.

Every failure is a CognitoError with a `code` (Cognito's `__type`, or network, http_5xx, bad_reply) and `hold`: True
when trying again could lock the account (a refused password, an MFA challenge, an unknown 4xx). Error texts never
carry the username, password or a token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiohttp

POOL_ID = "us-east-1_trW4gH661"
CLIENT_ID = "4akjeqt9gtl8rgg1cksunipk9u"
TIMEOUT = 15.0

# RFC 5054, 3072-bit group, generator 2: the group Cognito uses.
N_HEX = (
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B2251"
    "4A08798E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C"
    "42E9A637ED6B0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007C"
    "B8A163BF0598DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED52907"
    "7096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC"
    "07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA051015728E5A8AAA"
    "C42DAD33170D04507A33A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4"
    "C7ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864D87602733EC86A64"
    "521F2B18177B200CBBE117577A615D6C770988C0BAD946E208E24FA074E5AB3143DB5BFCE0FD108E4B"
    "82D120A93AD2CAFFFFFFFFFFFFFFFF"
)
N = int(N_HEX, 16)
G = 2
INFO = b"Caldera Derived Key"

# Trying again after these cannot lock the account.
TRANSIENT = frozenset(
    {"TooManyRequestsException", "LimitExceededException", "InternalErrorException", "network", "http_5xx", "bad_reply"}
)


class CognitoError(Exception):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code

    @property
    def hold(self) -> bool:
        return self.code not in TRANSIENT


@dataclass(frozen=True)
class Identity:
    user_id: str
    api_key: str = field(repr=False)
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)


def pad_hex(value: int | str) -> str:
    """Hex as Cognito hashes big integers: even length, and a 00 in front when the top bit is set (two's complement)."""
    text = value if isinstance(value, str) else format(value, "x")
    if len(text) % 2:
        text = "0" + text
    elif text[0] in "89abcdefABCDEF":
        text = "00" + text
    return text


def _h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_hex(*parts: int | str) -> int:
    return int(_h(bytes.fromhex("".join(pad_hex(p) for p in parts))), 16)


K = hash_hex(N, G)


def hkdf16(ikm: bytes, salt: bytes) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, INFO + b"\x01", hashlib.sha256).digest()[:16]


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def timestamp(now: datetime) -> str:
    """'Sun Sep 7 03:04:05 UTC 2026': English names, the day without a leading zero, as Cognito wants."""
    now = now.astimezone(UTC)
    return f"{_DAYS[now.weekday()]} {_MONTHS[now.month - 1]} {now.day} {now:%H:%M:%S} UTC {now.year}"


class Srp:
    """The client half of Cognito's SRP-6a."""

    def __init__(self, pool_id: str = POOL_ID, a: int | None = None) -> None:
        self.pool_name = pool_id.split("_", 1)[1]
        self.a = a if a is not None else secrets.randbits(1024) % N
        self.A = pow(G, self.a, N)
        if self.A % N == 0:  # pragma: no cover - 2**-3000
            raise CognitoError("SRP check failed", "srp")

    @property
    def srp_a(self) -> str:
        return format(self.A, "x")

    def key(self, user_id_for_srp: str, password: str, salt_hex: str, srp_b_hex: str) -> bytes:
        B = int(srp_b_hex, 16)
        if B % N == 0:
            raise CognitoError("SRP check failed: B", "bad_reply")
        u = hash_hex(self.A, B)
        if u == 0:
            raise CognitoError("SRP check failed: u", "bad_reply")
        inner = _h(f"{self.pool_name}{user_id_for_srp}:{password}".encode())
        x = int(_h(bytes.fromhex(pad_hex(salt_hex) + inner)), 16)
        S = pow(B - K * pow(G, x, N), self.a + u * x, N)
        return hkdf16(bytes.fromhex(pad_hex(S)), bytes.fromhex(pad_hex(u)))

    def signature(self, key: bytes, user_id_for_srp: str, secret_block: str, when: str) -> str:
        msg = self.pool_name.encode() + user_id_for_srp.encode() + base64.b64decode(secret_block) + when.encode()
        return base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()


class Client:
    def __init__(
        self, session: aiohttp.ClientSession, url: str, pool_id: str = POOL_ID, client_id: str = CLIENT_ID
    ) -> None:
        self.session = session
        self.url = url
        self.pool_id = pool_id
        self.client_id = client_id

    async def _call(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"AWSCognitoIdentityProviderService.{target}",
        }
        try:
            async with self.session.post(
                self.url, data=json.dumps(payload), headers=headers, timeout=aiohttp.ClientTimeout(total=TIMEOUT)
            ) as resp:
                status, raw = resp.status, await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CognitoError(f"{target}: {type(err).__name__}", "network") from None
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise CognitoError(f"{target}: HTTP {status}, not JSON", "http_5xx" if status >= 500 else "bad_reply") from None
        if status != 200:
            code = str(body.get("__type", "")).rsplit("#", 1)[-1] if isinstance(body, dict) else ""
            if status >= 500 and code not in TRANSIENT:
                code = "http_5xx"
            code = code or f"http_{status}"
            raise CognitoError(f"{target}: HTTP {status} {code}", code)
        if not isinstance(body, dict):
            raise CognitoError(f"{target}: not an object", "bad_reply")
        return body

    async def _identity(self, access_token: str, refresh_token: str | None) -> Identity:
        user = await self._call("GetUser", {"AccessToken": access_token})
        attrs = user.get("UserAttributes")
        if not isinstance(attrs, list):
            raise CognitoError("GetUser: no attributes", "bad_reply")
        values = {a.get("Name"): a.get("Value") for a in attrs if isinstance(a, dict)}
        user_id, api_key = values.get("custom:user_id"), values.get("custom:api_key")
        if not user_id or not api_key:
            raise CognitoError("the account has no custom:user_id or custom:api_key", "account")
        return Identity(str(user_id), str(api_key), access_token, refresh_token)

    async def sign_in(self, username: str, password: str, now: datetime | None = None) -> Identity:
        try:
            return await self._sign_in(username, password, now)
        except (ValueError, TypeError, KeyError, AttributeError) as err:  # never str(err): it may quote a secret
            raise CognitoError(f"sign-in reply not understood ({type(err).__name__})", "bad_reply") from None

    async def _sign_in(self, username: str, password: str, now: datetime | None) -> Identity:
        srp = Srp(self.pool_id)
        init = await self._call(
            "InitiateAuth",
            {"AuthFlow": "USER_SRP_AUTH", "ClientId": self.client_id,
             "AuthParameters": {"USERNAME": username, "SRP_A": srp.srp_a}},
        )
        if init.get("ChallengeName") != "PASSWORD_VERIFIER":
            raise CognitoError(f"unexpected challenge {init.get('ChallengeName')!r}", "challenge")
        params = init.get("ChallengeParameters") or {}
        for name in ("USER_ID_FOR_SRP", "SALT", "SRP_B", "SECRET_BLOCK"):
            if not isinstance(params.get(name), str):
                raise CognitoError(f"challenge without {name}", "bad_reply")
        uid = params["USER_ID_FOR_SRP"]
        when = timestamp(now or datetime.now(UTC))
        key = srp.key(uid, password, params["SALT"], params["SRP_B"])
        answer = await self._call(
            "RespondToAuthChallenge",
            {"ChallengeName": "PASSWORD_VERIFIER", "ClientId": self.client_id,
             "ChallengeResponses": {
                 "USERNAME": params.get("USERNAME", username),
                 "PASSWORD_CLAIM_SECRET_BLOCK": params["SECRET_BLOCK"],
                 "PASSWORD_CLAIM_SIGNATURE": srp.signature(key, uid, params["SECRET_BLOCK"], when),
                 "TIMESTAMP": when,
             }},
        )
        if answer.get("ChallengeName"):
            raise CognitoError(f"unsupported challenge {answer['ChallengeName']!r} (MFA?)", "challenge")
        result = answer.get("AuthenticationResult") or {}
        if not result.get("AccessToken"):
            raise CognitoError("no access token", "bad_reply")
        return await self._identity(result["AccessToken"], result.get("RefreshToken"))

    async def refresh(self, refresh_token: str) -> Identity:
        try:
            answer = await self._call(
                "InitiateAuth",
                {"AuthFlow": "REFRESH_TOKEN_AUTH", "ClientId": self.client_id,
                 "AuthParameters": {"REFRESH_TOKEN": refresh_token}},
            )
            result = answer.get("AuthenticationResult") or {}
            if not result.get("AccessToken"):
                raise CognitoError("no access token in the refresh", "bad_reply")
            return await self._identity(result["AccessToken"], result.get("RefreshToken") or refresh_token)
        except (ValueError, TypeError, KeyError, AttributeError) as err:
            raise CognitoError(f"refresh reply not understood ({type(err).__name__})", "bad_reply") from None
