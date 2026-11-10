"""Stand-ins for Whisker's cloud: Cognito (a real SRP-6a server), the REST API and the SignalR data hub."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime
from typing import Any

import msgpack
from aiohttp import WSMsgType, web

from ting_recorder import cognito, signalr
from ting_recorder.cognito import G, K, N, hash_hex, hkdf16, pad_hex

USER_ID_FOR_SRP = "6a1b6e1c-0000-4000-8000-00000000abcd"
USER_ID = "user-123"
API_KEY = "api-key-xyz"


class FakeCognito:
    """The server half of Cognito's SRP-6a, plus refresh tokens and GetUser."""

    def __init__(self, username: str = "owner@example.com", password: str = "correct horse",
                 pool_id: str = cognito.POOL_ID, mfa: bool = False) -> None:
        self.username, self.password, self.mfa = username, password, mfa
        self.pool_name = pool_id.split("_", 1)[1]
        self.salt = secrets.token_hex(16)
        inner = hashlib.sha256(f"{self.pool_name}{USER_ID_FOR_SRP}:{password}".encode()).hexdigest()
        x = int(hashlib.sha256(bytes.fromhex(pad_hex(self.salt) + inner)).hexdigest(), 16)
        self.v = pow(G, x, N)
        self.pending: dict[str, Any] = {}
        self.refresh_tokens: set[str] = set()
        self.access_tokens: set[str] = set()
        self.calls: list[str] = []
        self.fail_next: list[tuple[int, str]] = []

    def initiate(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        params = body["AuthParameters"]
        if body["AuthFlow"] == "REFRESH_TOKEN_AUTH":
            if params["REFRESH_TOKEN"] not in self.refresh_tokens:
                return 400, {"__type": "NotAuthorizedException", "message": "Invalid Refresh Token"}
            token = secrets.token_hex(8)
            self.access_tokens.add(token)
            return 200, {"AuthenticationResult": {"AccessToken": token}}
        if params["USERNAME"] != self.username:
            return 400, {"__type": "UserNotFoundException"}
        b = secrets.randbits(1024) % N
        B = (K * self.v + pow(G, b, N)) % N
        secret_block = base64.b64encode(secrets.token_bytes(64)).decode()
        self.pending[secret_block] = (int(params["SRP_A"], 16), b, B)
        return 200, {"ChallengeName": "PASSWORD_VERIFIER", "ChallengeParameters": {
            "USER_ID_FOR_SRP": USER_ID_FOR_SRP, "SALT": self.salt, "SRP_B": format(B, "x"),
            "SECRET_BLOCK": secret_block, "USERNAME": USER_ID_FOR_SRP}}

    def respond(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        r = body["ChallengeResponses"]
        A, b, B = self.pending.pop(r["PASSWORD_CLAIM_SECRET_BLOCK"])
        u = hash_hex(A, B)
        S = pow(A * pow(self.v, u, N), b, N)
        key = hkdf16(bytes.fromhex(pad_hex(S)), bytes.fromhex(pad_hex(u)))
        msg = (self.pool_name.encode() + USER_ID_FOR_SRP.encode()
               + base64.b64decode(r["PASSWORD_CLAIM_SECRET_BLOCK"]) + r["TIMESTAMP"].encode())
        expected = base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()
        if not hmac.compare_digest(expected, r["PASSWORD_CLAIM_SIGNATURE"]):
            return 400, {"__type": "NotAuthorizedException", "message": "Incorrect username or password."}
        if self.mfa:
            return 200, {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "x"}
        access, refresh = secrets.token_hex(8), secrets.token_hex(8)
        self.access_tokens.add(access)
        self.refresh_tokens.add(refresh)
        return 200, {"AuthenticationResult": {"AccessToken": access, "RefreshToken": refresh}}

    def get_user(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if body["AccessToken"] not in self.access_tokens:
            return 400, {"__type": "NotAuthorizedException"}
        return 200, {"Username": USER_ID_FOR_SRP, "UserAttributes": [
            {"Name": "custom:user_id", "Value": USER_ID}, {"Name": "custom:api_key", "Value": API_KEY},
            {"Name": "email", "Value": self.username}]}

    async def handle(self, request: web.Request) -> web.Response:
        target = request.headers["X-Amz-Target"].rsplit(".", 1)[-1]
        self.calls.append(target)
        if self.fail_next:
            status, code = self.fail_next.pop(0)
            return web.json_response({"__type": code}, status=status)
        body = json.loads(await request.text())
        status, reply = {"InitiateAuth": self.initiate, "RespondToAuthChallenge": self.respond,
                         "GetUser": self.get_user}[target](body)
        return web.json_response(reply, status=status)


def combo_frame(serial: str, ts: datetime, volts: float, hifi: float = 20.0, hi: float = 124.0,
                lo: float = 118.0) -> bytes:
    payload = {"Voltage": volts, "VoltageHi": hi, "VoltageLo": lo, "AveragePeaksMax": hifi, "DataTimeUtc": ts}
    return signalr.frame([1, {}, None, "updateComboBinaryData", [payload], []])


def categorical_frame(records: list[tuple[str, str, datetime]]) -> bytes:
    payload = [{"Category": c, "Value": v, "ObsTime": t} for c, v, t in records]
    return signalr.frame([1, {}, None, "updateGraphMultiCategorical", [payload], []])


class FakeHub:
    """A SignalR hub: handshake, InitializeStreaming acks, then whatever frames the test queues."""

    def __init__(self, refuse: bool = False) -> None:
        self.refuse = refuse
        self.subscriptions: list[dict[str, Any]] = []
        self.released: list[str] = []
        self.frames: list[bytes] = []
        self.connections = 0
        self.headers: list[dict[str, str]] = []
        self.close_after_frames = False

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        self.headers.append(dict(request.headers))
        async for msg in ws:
            if msg.type == WSMsgType.BINARY and msg.data.startswith(b"{"):
                await ws.send_bytes(b"{}" + signalr.RS)
                continue
            if msg.type != WSMsgType.BINARY:
                continue
            for body in signalr.split(msg.data):
                m = msgpack.unpackb(body, raw=False, timestamp=3)
                if m[0] == 1 and m[3] == "InitializeStreaming":
                    self.subscriptions.append(m[4][0])
                    if self.refuse:
                        await ws.send_bytes(signalr.frame([3, {}, m[2], 1, "Unauthorized"]))
                        continue
                    await ws.send_bytes(signalr.frame([3, {}, m[2], 2]))
                    if m[4][0]["DataElement"] == "ComboBinaryData":
                        for f in self.frames:
                            await ws.send_bytes(f)
                        if self.close_after_frames:
                            await ws.send_bytes(signalr.frame([7, "bye", False]))
                elif m[0] == 1 and m[3] == "UnInitializeStreaming":
                    self.released.append(m[4][0]["DataElement"])
        return ws


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)
