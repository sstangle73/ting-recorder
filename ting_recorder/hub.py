"""One live-stream session per Ting sensor on Whisker's SignalR data hub, kept up for good.

1. WebSocket to the hub with `Origin: ionic://localhost` and `x-wl-api-key` (15 s to connect).
2. MessagePack handshake (10 s).
3. InitializeStreaming ComboBinaryData (required), then frequency and thdMin/thdAvg/thdMax (optional; a refusal is
   logged once). Arguments: [{"StationId": serial, "DataElement": element}, api_key, user_id].
4. Frames go to `on_frame`; a Ping every 5 s.

It never sends UnInitializeStreaming: the hub serves several clients per sensor, and a release from any one of them
ends the stream for all, the Ting phone app's live view included.

A session ends when no voltage arrived for `stale` seconds (also the grace after subscribing), on the hub's Close,
or on a socket error. The next attempt follows after 5 s doubling to 5 min, jittered, reset once a session streamed
for a minute; after a stale end (the hub works, the sensor is silent: no power at the house, or its Wi-Fi is down)
after about 5 s. A refused subscription renews the identity once (refresh token first); refusals in a row after
that wait 5 min doubling to 1 h.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from . import decode, signalr
from .cognito import Identity
from .identity import IdentityManager, Unavailable

log = logging.getLogger(__name__)

CONNECT_TIMEOUT, HANDSHAKE_TIMEOUT, INVOKE_TIMEOUT = 15.0, 10.0, 10.0
PING_EVERY = 5.0
BACKOFF_MIN, BACKOFF_MAX = 5.0, 300.0
STALE_RETRY = 5.0
STABLE_AFTER = 60.0
REFUSED_MIN, REFUSED_MAX = 300.0, 3600.0
EXPECTED = (ConnectionError, aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, signalr.ProtocolError, OSError)

FrameHandler = Callable[[str, list[decode.Combo | decode.Categorical], float], None]
EventHandler = Callable[[str, str, dict[str, Any]], None]


class Refused(Exception):
    pass


class Stale(Exception):
    pass


class HubClosed(ConnectionError):
    pass


@dataclass
class Status:
    """What /metrics and the Health page show for one sensor's stream."""

    serial: str
    connected: bool = False
    subscribed: list[str] = field(default_factory=list)
    last_reading_monotonic: float | None = None
    last_arrival: float | None = None
    connects: dict[str, int] = field(default_factory=dict)
    ends: dict[str, int] = field(default_factory=dict)
    discarded: dict[str, int] = field(default_factory=dict)
    last_error: str | None = None

    def bump(self, table: dict[str, int], key: str) -> None:
        table[key] = table.get(key, 0) + 1


class HubSession:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        serial: str,
        identities: IdentityManager,
        on_frame: FrameHandler,
        *,
        url: str,
        stale: float = 60.0,
        on_event: EventHandler | None = None,
    ) -> None:
        self.session = session
        self.serial = serial
        self.identities = identities
        self.on_frame = on_frame
        self.on_event = on_event or (lambda *_: None)
        self.url = url
        self.stale = stale
        self.status = Status(serial)
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._receiver: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[str | None]] = {}
        self._next_id = 0
        self._last_voltage = 0.0
        self._refusals = 0
        self._optional_logged: set[str] = set()

    async def run(self, stop: asyncio.Event) -> None:
        backoff = BACKOFF_MIN
        refused: Identity | None = None
        while not stop.is_set():
            try:
                identity = await self.identities.get(refused)
            except Unavailable as err:
                self.on_event(self.serial, "auth_wait", {"reason": err.reason})
                await _until(stop, self.identities.wait(min(err.retry_in, 300.0)))
                continue
            refused = None
            started = time.monotonic()
            delay: float | None = None
            reason = "error"
            try:
                reason = await self._once(identity, stop)
            except Refused as err:
                reason = "refused"
                self._refusals += 1
                self.status.bump(self.status.connects, "refused")
                if self._refusals == 1:
                    log.error("%s: subscription refused (%s); renewing the sign-in once", self.serial, err)
                    refused, delay = identity, BACKOFF_MIN * random.uniform(0.8, 1.2)
                else:
                    delay = min(REFUSED_MIN * 2 ** min(self._refusals - 2, 10) * random.uniform(1.0, 1.2),
                                REFUSED_MAX)
                    log.error("%s: refused %d times in a row; next try in %.0f min", self.serial, self._refusals,
                              delay / 60)
            except Stale as err:
                reason = "stale"
                log.warning("%s: %s; reconnecting", self.serial, err)
            except HubClosed as err:
                reason = "hub_close"
                log.warning("%s: %s", self.serial, err)
            except EXPECTED as err:
                reason = "socket"
                self.status.last_error = f"{type(err).__name__}: {err}"[:200]
                log.warning("%s: stream ended: %s", self.serial, self.status.last_error)
            except Exception as err:  # noqa: BLE001 - a bug: log loudly, then carry on like any failure
                self.status.last_error = f"{type(err).__name__}: {err}"[:200]
                log.exception("%s: unexpected error in the stream session", self.serial)
            finally:
                await self._teardown()
            if reason != "refused":
                self.status.bump(self.status.ends, reason)
            self.on_event(self.serial, "disconnected", {"reason": reason})
            if stop.is_set():
                break
            if delay is None and reason == "stale":
                backoff, delay = BACKOFF_MIN, STALE_RETRY * random.uniform(0.8, 1.2)
            if delay is None:
                last = self.status.last_reading_monotonic
                if last is not None and last - started > STABLE_AFTER:
                    backoff = BACKOFF_MIN
                delay = backoff * random.uniform(0.8, 1.2)
                backoff = min(backoff * 2, BACKOFF_MAX)
            await _until(stop, asyncio.sleep(delay))

    async def _once(self, identity: Identity, stop: asyncio.Event) -> str:
        self.on_event(self.serial, "connecting", {})
        try:
            self._ws = await asyncio.wait_for(
                self.session.ws_connect(
                    self.url,
                    headers={"Origin": "ionic://localhost", "x-wl-api-key": identity.api_key},
                    heartbeat=None,
                    max_msg_size=4 * 1024 * 1024,
                ),
                CONNECT_TIMEOUT,
            )
            await self._ws.send_bytes(signalr.HANDSHAKE)
            reply = await self._ws.receive(timeout=HANDSHAKE_TIMEOUT)
            if reply.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                raise signalr.ProtocolError(f"handshake got {reply.type.name}")
            leftover = signalr.parse_handshake(reply.data)
        except EXPECTED:
            self.status.bump(self.status.connects, "error")
            raise
        receiver = self._receiver = asyncio.create_task(self._receive(leftover))
        receiver.add_done_callback(self._fail_pending)
        pinger = asyncio.create_task(self._ping())
        try:
            await self._subscribe(identity)
            self.status.bump(self.status.connects, "ok")
            self._refusals = 0
            self.status.connected = True
            self._last_voltage = time.monotonic()
            self.on_event(self.serial, "connected", {"elements": list(self.status.subscribed)})
            return await self._watch(receiver, pinger, stop)
        finally:
            self.status.connected = False
            for task in (pinger, receiver):
                task.cancel()
            await asyncio.gather(pinger, receiver, return_exceptions=True)

    def _args(self, identity: Identity, element: str) -> list[Any]:
        return [{"StationId": self.serial, "DataElement": element}, identity.api_key, identity.user_id]

    async def _subscribe(self, identity: Identity) -> None:
        error = await self._invoke("InitializeStreaming", self._args(identity, decode.COMBO_ELEMENT))
        if error is not None:
            raise Refused(error or "refused without a reason")
        subscribed = [decode.COMBO_ELEMENT]
        results = await asyncio.gather(
            *(self._invoke("InitializeStreaming", self._args(identity, e)) for e in decode.CATEGORIES),
            return_exceptions=True,
        )
        for element, result in zip(decode.CATEGORIES, results, strict=True):
            if result is None:
                subscribed.append(element)
            elif element not in self._optional_logged:
                self._optional_logged.add(element)
                log.info("%s: optional stream %s unavailable: %s", self.serial, element, result)
        self.status.subscribed = subscribed

    async def _invoke(self, target: str, args: list[Any]) -> str | None:
        assert self._ws is not None
        if self._receiver is not None and self._receiver.done():  # nothing could ever answer
            raise ConnectionError("the receiver has ended")
        self._next_id += 1
        invocation_id = str(self._next_id)
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._pending[invocation_id] = future
        try:
            await self._ws.send_bytes(signalr.invocation(invocation_id, target, args))
            return await asyncio.wait_for(future, INVOKE_TIMEOUT)
        finally:
            self._pending.pop(invocation_id, None)

    def _fail_pending(self, receiver: asyncio.Task[None]) -> None:
        reason = None if receiver.cancelled() else receiver.exception()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(reason or ConnectionError("connection closed"))

    async def _ping(self) -> None:
        while self._ws is not None and not self._ws.closed:
            await asyncio.sleep(PING_EVERY)
            if self._ws is None or self._ws.closed:
                return
            await self._ws.send_bytes(signalr.ping())

    async def _receive(self, leftover: bytes) -> None:
        if leftover:
            self.handle(leftover)
        assert self._ws is not None
        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                try:
                    self.handle(msg.data)
                except signalr.ProtocolError as err:
                    self.status.bump(self.status.discarded, "protocol")
                    log.debug("%s: undecodable frame: %s", self.serial, err)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise ConnectionError(f"websocket error: {self._ws.exception()}")
        raise ConnectionError(f"websocket closed (code {self._ws.close_code})")

    def handle(self, data: bytes) -> None:
        """One binary frame. Raises HubClosed on the hub's Close."""
        arrival = time.time()
        for msg in signalr.decode(data):
            if msg.kind == signalr.COMPLETION and msg.invocation_id is not None:
                future = self._pending.get(msg.invocation_id)
                if future is not None and not future.done():
                    future.set_result(msg.error)
            elif msg.kind == signalr.CLOSE:
                raise HubClosed(f"hub sent Close: {msg.error or 'no reason'}")
            elif msg.kind == signalr.INVOCATION and msg.target:
                if msg.target in decode.IGNORED_TARGETS:
                    continue
                try:
                    found = decode.readings(self.serial, msg.target, msg.args or [])
                except decode.Discarded as err:
                    self.status.bump(self.status.discarded, str(err))
                    continue
                if not found:
                    continue
                if any(isinstance(r, decode.Combo) for r in found):
                    self._last_voltage = self.status.last_reading_monotonic = time.monotonic()
                self.status.last_arrival = arrival
                try:
                    self.on_frame(self.serial, found, arrival)
                except Exception:  # noqa: BLE001 - a storage bug must not stop the stream
                    self.status.bump(self.status.discarded, "handler")
                    log.exception("%s: error storing readings", self.serial)

    async def _watch(self, receiver: asyncio.Task[None], pinger: asyncio.Task[None], stop: asyncio.Event) -> str:
        stopper = asyncio.ensure_future(stop.wait())
        try:
            while True:
                left = self._last_voltage + self.stale - time.monotonic()
                if left <= 0:
                    raise Stale(f"no voltage for {self.stale:.0f} s")
                done, _ = await asyncio.wait({receiver, pinger, stopper}, timeout=left,
                                             return_when=asyncio.FIRST_COMPLETED)
                if stopper in done:
                    return "shutdown"
                if receiver in done:
                    receiver.result()
                    raise ConnectionError("receiver ended")
                if pinger in done:
                    pinger.result()
                    raise ConnectionError("pinger ended")
        finally:
            stopper.cancel()

    async def _teardown(self) -> None:
        ws, self._ws = self._ws, None
        self.status.connected = False
        self.status.subscribed = []
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("connection closed"))
        self._pending.clear()
        if ws is not None and not ws.closed:
            try:
                await asyncio.wait_for(ws.close(), 5)
            except (TimeoutError, *EXPECTED):
                pass


async def _until(stop: asyncio.Event, awaitable: Any) -> None:
    """Await `awaitable` unless `stop` is set first."""
    tasks = {asyncio.ensure_future(awaitable), asyncio.ensure_future(stop.wait())}
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
