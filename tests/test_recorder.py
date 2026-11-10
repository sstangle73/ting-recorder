"""The whole recorder against a fake Whisker cloud: sign-in, device list, stream, REST polls, notifications."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from aiohttp import web
from aiohttp.test_utils import TestServer

from ting_recorder import config, metrics
from ting_recorder.main import Recorder

from .fakes import USER_ID, FakeCognito, FakeHub, categorical_frame, combo_frame

SERIAL = "TNG000123"


def cloud(fake_cognito: FakeCognito, hub: FakeHub, hazard: str = "NoHazards") -> web.Application:
    async def user(request: web.Request) -> web.Response:
        assert request.match_info["uid"] == USER_ID
        assert request.headers["Authorization"].startswith("Bearer ")
        return web.json_response({"devices": [{"serialNumber": SERIAL, "name": "Kitchen", "version": "SparkFault 2.6.17", "siteId": 9,
                                               "isFire": False, "fireHazardStatus": {"efhStatus": {"status": hazard}}}]})

    async def conditions(request: web.Request) -> web.Response:
        return web.json_response({"currentTemperatures": {"9": 4.5}, "currentOutageRisks": {"9": 3}})

    async def notes(request: web.Request) -> web.Response:
        return web.json_response({"items": [
            {"id": "n1", "eventType": "PowerOutage", "eventTimestampUtc": "0001-01-01T00:00:00",
             "eventTimestampLocal": "2026-11-01T02:00:00-04:00", "serialNumber": SERIAL, "title": "Outage"},
        ]})

    app = web.Application()
    app.router.add_post("/", fake_cognito.handle)
    app.router.add_get("/api/v1/Users/{uid}", user)
    app.router.add_get("/api/v1/Users/{uid}/conditions", conditions)
    app.router.add_get("/api/v1/Notifications/history/{uid}", notes)
    app.router.add_get("/dataHub", hub.handle)
    return app


async def test_recorder_end_to_end(tmp_path):
    fc, hub = FakeCognito(), FakeHub()
    now = datetime.now(UTC).replace(microsecond=0)
    for i in range(40):
        t = now + timedelta(milliseconds=250 * i)
        hub.frames.append(combo_frame(SERIAL, t, 120.0 + i / 100))
        hub.frames.append(categorical_frame([("frequency", "60.002", t)]))
    hub.frames.append(categorical_frame([("thdMin", "0.03", now), ("thdAvg", "0.04", now), ("thdMax", "0.05", now)]))
    srv = TestServer(cloud(fc, hub))
    await srv.start_server()
    base = str(srv.make_url("")).rstrip("/")
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "email").write_text(fc.username)
    (tmp_path / "s" / "password").write_text(fc.password)
    cfg = config.load({"DB_PATH": str(tmp_path / "t.db"), "TING_SECRETS_DIR": str(tmp_path / "s"),
                       "TING_COGNITO_URL": base + "/", "TING_API_URL": base,
                       "TING_HUB_URL": base.replace("http", "ws") + "/dataHub",
                       "TING_NAMES": f"{SERIAL}=Hall"})
    rec = Recorder(cfg)
    await rec.start()
    try:
        async with asyncio.timeout(10):
            while not (rec.store.written >= 40 and rec.device_states and rec.counts.get("notifications")):
                await asyncio.sleep(0.05)
        assert rec.serials == [SERIAL]
        assert rec.device_states[SERIAL].hazard == "no_hazards" and rec.device_states[SERIAL].outdoor_c == 4.5
        assert rec.ongoing_outage[SERIAL] is True  # an outage with no restore after it
        assert rec.store.latest[SERIAL].thd == (0.03, 0.04, 0.05)
        text = metrics.render(rec)
        assert f'ting_stream_up{{serial="{SERIAL}",name="Hall"}} 1' in text
        assert 'ting_signins_total{method="password",result="ok"} 1' in text
        assert hub.released == []
        assert fc.calls.count("RespondToAuthChallenge") == 1  # one sign-in serves the stream and the polls
    finally:
        await rec.close()
        await srv.close()
    rows = __import__("sqlite3").connect(tmp_path / "t.db").execute(
        "SELECT kind FROM sessions ORDER BY id").fetchall()
    assert [r[0] for r in rows][0] == "started" and ("stopped",) in rows


async def test_late_credentials_sign_in_and_poll_at_once_with_the_app_name(tmp_path):
    """No login at start; once the files appear the next check signs in, and the hazard poll follows at once
    (not after REST_INTERVAL_SECONDS). With no TING_NAMES the sensor carries its name from the Ting app."""
    fc, hub = FakeCognito(), FakeHub()
    now = datetime.now(UTC).replace(microsecond=0)
    hub.frames.append(combo_frame(SERIAL, now, 120.5))
    srv = TestServer(cloud(fc, hub))
    await srv.start_server()
    base = str(srv.make_url("")).rstrip("/")
    (tmp_path / "s").mkdir()
    cfg = config.load({"DB_PATH": str(tmp_path / "t.db"), "TING_SECRETS_DIR": str(tmp_path / "s"),
                       "TING_COGNITO_URL": base + "/", "TING_API_URL": base,
                       "TING_HUB_URL": base.replace("http", "ws") + "/dataHub"})
    rec = Recorder(cfg)
    await rec.start()
    try:
        async with asyncio.timeout(5):
            while "user" not in rec.rest_errors:
                await asyncio.sleep(0.05)
        assert "credentials files change" in rec.rest_errors["user"]
        (tmp_path / "s" / "email").write_text(fc.username)
        (tmp_path / "s" / "password").write_text(fc.password)
        assert rec.identities is not None and rec.identities.check_credentials()
        async with asyncio.timeout(5):
            while not (rec.device_states and rec.store.written >= 1):
                await asyncio.sleep(0.05)
        assert "user" not in rec.rest_errors
        assert rec.name_for(SERIAL) == "Kitchen"
        assert f'ting_stream_up{{serial="{SERIAL}",name="Kitchen"}} 1' in metrics.render(rec)
    finally:
        await rec.close()
        await srv.close()
