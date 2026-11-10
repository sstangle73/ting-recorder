from __future__ import annotations

import asyncio

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from ting_recorder import hub as hubmod
from ting_recorder.cognito import Identity
from ting_recorder.hub import HubSession

from .fakes import API_KEY, USER_ID, FakeHub, categorical_frame, combo_frame, utc


class OneIdentity:
    def __init__(self) -> None:
        self.refused: list[Identity] = []
        self.n = 0
        self.state = "ok"

    async def get(self, refused=None):
        if refused is not None:
            self.refused.append(refused)
        self.n += 1
        return Identity(USER_ID, API_KEY, f"access{self.n}", "r")

    async def wait(self, seconds):
        await asyncio.sleep(0)


async def run_hub(fake: FakeHub, until, stale=60.0, timeout=5.0):
    app = web.Application()
    app.router.add_get("/dataHub", fake.handle)
    srv = TestServer(app)
    await srv.start_server()
    got = []
    events = []
    stop = asyncio.Event()
    async with aiohttp.ClientSession() as session:
        hs = HubSession(session, "TNG1", OneIdentity(), lambda s, r, a: got.extend(r),
                        url=str(srv.make_url("/dataHub")).replace("http", "ws"), stale=stale,
                        on_event=lambda s, k, d: events.append((k, d)))
        task = asyncio.create_task(hs.run(stop))
        try:
            async with asyncio.timeout(timeout):
                while not until(got, events, hs):
                    await asyncio.sleep(0.02)
        finally:
            stop.set()
            await asyncio.wait_for(task, 5)
    await srv.close()
    return hs, got, events


async def test_streams_and_never_releases():
    fake = FakeHub()
    t = utc(2026, 11, 9, 12)
    fake.frames = [combo_frame("TNG1", t, 121.0), categorical_frame([("frequency", "60.001", t)])]
    hs, got, events = await run_hub(fake, lambda g, e, h: len(g) >= 2)
    assert {type(r).__name__ for r in got} == {"Combo", "Categorical"}
    assert [s["DataElement"] for s in fake.subscriptions][:1] == ["ComboBinaryData"]
    assert {s["DataElement"] for s in fake.subscriptions} == {"ComboBinaryData", "frequency", "thdMin", "thdAvg", "thdMax"}
    assert fake.headers[0]["x-wl-api-key"] == API_KEY and fake.headers[0]["Origin"] == "ionic://localhost"
    assert fake.released == []  # releasing would cut off the Ting app's own live view
    assert ("connected", {"elements": ["ComboBinaryData", "frequency", "thdMin", "thdAvg", "thdMax"]}) in events


async def test_refused_subscription_renews_identity(monkeypatch):
    monkeypatch.setattr(hubmod, "BACKOFF_MIN", 0.01)
    fake = FakeHub(refuse=True)
    hs, _, _ = await run_hub(fake, lambda g, e, h: h.status.connects.get("refused", 0) >= 2)
    assert hs.status.connects["refused"] >= 2
    assert hs.identities.refused  # renewed after the first refusal


async def test_stale_reconnects(monkeypatch):
    monkeypatch.setattr(hubmod, "STALE_RETRY", 0.01)
    fake = FakeHub()
    fake.frames = [combo_frame("TNG1", utc(2026, 11, 9, 12), 121.0)]
    hs, _, events = await run_hub(fake, lambda g, e, h: fake.connections >= 2, stale=0.3)
    assert hs.status.ends.get("stale", 0) >= 1
    assert ("disconnected", {"reason": "stale"}) in events


async def test_hub_close(monkeypatch):
    monkeypatch.setattr(hubmod, "BACKOFF_MIN", 0.01)
    fake = FakeHub()
    fake.frames = [combo_frame("TNG1", utc(2026, 11, 9, 12), 121.0)]
    fake.close_after_frames = True
    hs, _, _ = await run_hub(fake, lambda g, e, h: h.status.ends.get("hub_close", 0) >= 1)
    assert hs.status.ends["hub_close"] >= 1


def test_bad_frame_is_counted_not_fatal():
    hs = HubSession(None, "TNG1", OneIdentity(), lambda *a: None, url="ws://x")  # type: ignore[arg-type]
    from ting_recorder import signalr

    hs.handle(signalr.frame([1, {}, None, "updateComboBinaryData", [{"Voltage": "x"}], []]))
    assert hs.status.discarded
