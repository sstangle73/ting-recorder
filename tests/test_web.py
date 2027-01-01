from __future__ import annotations

import os
import re
import stat
import time

import pytest
from fastapi.testclient import TestClient

from ting_recorder import auth, config, demo, metrics, mqtt
from ting_recorder.main import Recorder, main
from ting_recorder.store import Latest
from ting_recorder.web import create_app


@pytest.fixture
def rec(tmp_path):
    cfg = config.load({"DB_PATH": str(tmp_path / "t.db"), "BACKUP_DIR": str(tmp_path / "b"), "TING_DEMO": "1",
                       "TOKEN_FILE": str(tmp_path / "token"), "TZ": "America/New_York",
                       "TING_NAMES": f"{demo.SERIAL}=Kitchen"})
    r = Recorder(cfg)
    r.serials = [demo.SERIAL]
    demo.seed(r.store, cfg, days=40, raw_hours=3)
    r.device_states = demo.device_states(r.serials)
    r.last_poll_ms = int(time.time() * 1000)
    r._refresh_minutes()
    r._refresh_counts()
    yield r
    r.store.close()


@pytest.fixture
def client(rec):
    return TestClient(create_app(rec))


@pytest.mark.parametrize("path", ["/", "/history", "/events", "/quality", "/status", "/login"])
def test_pages_render(client, path):
    r = client.get(path)
    assert r.status_code == 200 and "Ting recorder" in r.text and "Unofficial" in r.text
    # Scripts and styles carry a hash of their content, so an update never meets a cached old app.js.
    assert re.search(r'/static/app\.js\?v=[0-9a-f]{12}"', r.text) and "/static/style.css?v=" in r.text


def test_sensors_api(client):
    (s,) = client.get("/api/v1/sensors").json()
    assert s["serial"] == demo.SERIAL and s["name"] == "Kitchen" and s["hazard"] == "no_hazards"
    assert s["latest"]["voltage"] > 100 and s["last_minute"]["n"] == 240


@pytest.mark.parametrize("rng,res", [("2h", "raw"), ("24h", "minute"), ("30d", "hour"), ("1y", "day")])
def test_history_resolutions(client, rng, res):
    d = client.get(f"/api/v1/history?range={rng}").json()
    assert d["resolution"] == res and d["points"]


def test_live_events_quality_health(client):
    assert client.get("/api/v1/live?minutes=5").json()["points"]
    ev = client.get("/api/v1/events?range=1y").json()["events"]
    assert {e["source"] for e in ev} == {"ting", "recorder"}
    q = client.get("/api/v1/quality?range=30d").json()
    assert 0 < q["in_range"] <= 1 and q["histogram"] and q["daily"]
    h = client.get("/api/v1/health").json()
    assert h["ok"] and h["db"]["minutes"] > 0


def test_unknown_sensor_and_bad_range(client):
    assert client.get("/api/v1/live?serial=nope").status_code == 404
    assert client.get("/api/v1/history?start=10&end=5").status_code == 400


def test_csv_export(client):
    r = client.get("/export/minutes.csv?range=24h")
    lines = r.text.strip().splitlines()
    assert r.headers["content-type"].startswith("text/csv") and lines[0].startswith("time,voltage_min")
    assert "-05:00" in lines[1] or "-04:00" in lines[1]  # in the configured time zone


def test_raw_samples_export(client, rec):
    end = rec.store.latest[demo.SERIAL].ts_ms if rec.store.latest else int(time.time() * 1000)
    r = client.get(f"/export/samples.csv?start={end - 600_000}&end={end}")
    lines = r.text.strip().split("\n")
    assert r.status_code == 200 and lines[0] == "ts_ms,voltage,hifi,frequency" and len(lines) > 2000
    times = [int(x.split(",")[0]) for x in lines[1:]]
    assert times == sorted(set(times)) and end - 600_000 <= times[0] and times[-1] < end
    a, b = (client.get(f"/export/samples.csv?start={x}&end={y}").text.strip().split("\n")[1:]
            for x, y in ((end - 600_000, end - 300_000), (end - 300_000, end)))
    assert a + b == lines[1:]  # two halves make the whole: no reading twice, none missing


@pytest.mark.parametrize("q", ["start=10&end=5", "start=5&end=5", "start=0&end=90000001"])
def test_raw_samples_export_refuses_a_bad_range(client, q):
    assert client.get(f"/export/samples.csv?{q}").status_code == 400
    assert client.get("/export/samples.csv").status_code == 422


def test_metrics_text(client):
    text = client.get("/metrics").text
    assert f'ting_voltage_volts{{serial="{demo.SERIAL}",name="Kitchen"}}' in text
    assert "# TYPE ting_notifications_total counter" in text
    assert 'ting_minute_voltage_volts{stat="min"' in text and "ting_hazard_state{" in text
    for line in text.splitlines():  # every sample line parses as name{labels} value
        if line and not line.startswith("#"):
            float(line.rsplit(" ", 1)[1])


def test_health_endpoint(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"]


def test_token_guard(rec, tmp_path):
    rec.cfg.token_file.write_text("s3cret\n")
    c = TestClient(create_app(rec))
    assert c.get("/api/v1/sensors").status_code == 401
    assert c.get("/", follow_redirects=False).status_code == 303
    assert c.get("/metrics").status_code == 200 and c.get("/health").status_code == 200
    assert c.get("/api/v1/sensors", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert "That token isn" in c.post("/login", data={"token": "wrong"}).text
    c.post("/login", data={"token": "s3cret"}, follow_redirects=False)
    assert c.get("/api/v1/sensors").status_code == 200  # the session cookie


PUBLIC = {"/health", "/metrics", "/login", "/manifest.json"}


def test_every_other_route_needs_the_token(rec):
    # A new page or endpoint is guarded without anyone remembering to: only the public few answer without the token.
    rec.cfg.token_file.write_text("s3cret\n")
    app = create_app(rec)
    c = TestClient(app)
    gets = [r.path for r in app.routes if "GET" in getattr(r, "methods", ())]
    assert "/api/v1/sensors" in gets and "/export/minutes.csv" in gets
    for path in gets:
        r = c.get(path, follow_redirects=False)
        if path in PUBLIC:
            assert r.status_code == 200, path
        elif path.startswith(("/api/", "/export/")):
            assert r.status_code == 401 and r.json() == {"error": "sign in required"}, path
        else:
            assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert c.get("/static/app.js").status_code == 200


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "same-origin"},  # sensorpush-recorder's GHSA-j7mj-3739-5mg9
    {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate"},
    {"Origin": "http://testserver", "Referer": "http://testserver/"},
    {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1", "X-Forwarded-Proto": "https"},
    {"Authorization": "Basic czNjcmV0"},
    {"Authorization": "Bearer "},
    {"Authorization": "bearer s3cret"},
])
def test_no_client_header_stands_in_for_the_token(rec, headers):
    # Any client can send these, so none of them may prove anything.
    rec.cfg.token_file.write_text("s3cret\n")
    c = TestClient(create_app(rec))
    assert c.get("/api/v1/sensors", headers=headers).status_code == 401
    assert c.get("/", headers=headers, follow_redirects=False).status_code == 303


def test_a_bearer_is_judged_alone(rec):
    # A wrong bearer isn't rescued by a good session cookie riding along with it.
    rec.cfg.token_file.write_text("s3cret\n")
    c = TestClient(create_app(rec))
    c.post("/login", data={"token": "s3cret"}, follow_redirects=False)
    assert c.get("/api/v1/sensors").status_code == 200
    assert c.get("/api/v1/sensors", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_odd_input_is_refused_not_an_error(rec):
    # Text that isn't ASCII used to raise in compare_digest (a 500); now it's only wrong.
    rec.cfg.token_file.write_text("s3cret\n")
    c = TestClient(create_app(rec))
    assert c.get("/api/v1/sensors", headers={"Authorization": "Bearer s3crét".encode("latin-1")}).status_code == 401
    r = c.post("/login", data={"token": "s3crét ☃"})
    assert r.status_code == 200 and "That token isn" in r.text
    for cookie in ["9999999999.é", "١٢.abc", "-1.abc", "x.y", "abc", ""]:
        raw = f"{auth.COOKIE}={cookie}".encode()  # as raw bytes: the server reads them as latin-1
        assert c.get("/api/v1/sensors", headers={"Cookie": raw}).status_code == 401, cookie


def test_a_new_token_ends_old_sessions_without_a_restart(rec):
    rec.cfg.token_file.write_text("first\n")
    c = TestClient(create_app(rec))
    c.post("/login", data={"token": "first"}, follow_redirects=False)
    assert c.get("/api/v1/sensors").status_code == 200
    rec.cfg.token_file.write_text("second\n")
    assert c.get("/api/v1/sensors").status_code == 401
    assert c.get("/api/v1/sensors", headers={"Authorization": "Bearer second"}).status_code == 200
    rec.cfg.token_file.unlink()  # no token at all: open again, as documented
    assert TestClient(create_app(rec)).get("/api/v1/sensors").status_code == 200


def test_login_cookie_flags(rec):
    rec.cfg.token_file.write_text("s3cret\n")
    c = TestClient(create_app(rec))
    r = c.post("/login", data={"token": "s3cret"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=7776000" in cookie
    assert "s3cret" not in cookie  # a signed expiry, never the token itself
    https = TestClient(create_app(rec), base_url="https://testserver")
    assert "secure" in https.post("/login", data={"token": "s3cret"}, follow_redirects=False).headers["set-cookie"].lower()


def test_new_token_command(tmp_path, monkeypatch, capsys):
    path = tmp_path / "recorder-token"
    monkeypatch.setenv("TOKEN_FILE", str(path))
    monkeypatch.delenv("RECORDER_TOKEN", raising=False)
    with pytest.raises(SystemExit) as done:
        main(["new-token"])
    first = path.read_text().strip()
    out = capsys.readouterr().out
    assert done.value.code == 0 and re.fullmatch(r"[0-9a-f]{64}", first)
    assert first not in out and "64-character" in out  # says how long, never what
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(SystemExit) as done:  # an existing token is kept unless asked
        main(["new-token"])
    assert done.value.code == 1 and path.read_text().strip() == first
    with pytest.raises(SystemExit) as done:
        main(["new-token", "--replace"])
    second = path.read_text().strip()
    assert done.value.code == 0 and re.fullmatch(r"[0-9a-f]{64}", second) and second != first
    assert not path.with_name("recorder-token.new").exists()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.setenv("RECORDER_TOKEN", "from-env")  # the environment wins, so writing the file would do nothing
    with pytest.raises(SystemExit) as done:
        main(["new-token", "--replace"])
    assert done.value.code == 1 and path.read_text().strip() == second
    assert first not in capsys.readouterr().out + capsys.readouterr().err


def test_session_cookie_expiry():
    s = auth.make_session("t", now=1000)
    assert auth.valid_session("t", s, now=2000)
    assert not auth.valid_session("t", s, now=1000 + auth.SESSION_DAYS * 86400 + 1)
    assert not auth.valid_session("other", s, now=2000)
    assert not auth.allowed("t", "/status", None, None) and auth.allowed("t", "/health", None, None)
    assert not auth.allowed("t", "/healthx", None, None)


def test_mqtt_payloads(rec):
    payload = mqtt.state_payload(rec, demo.SERIAL)
    assert payload["hazard"] == "no_hazards" and payload["hazard_active"] == "OFF" and payload["voltage"]
    topics = dict(mqtt.discovery("ting/", "homeassistant/", demo.SERIAL, "Kitchen"))
    cfg = topics[f"homeassistant/sensor/ting_{demo.SERIAL}_voltage/config"]
    assert cfg["state_topic"] == f"ting/{demo.SERIAL}/state" and cfg["unit_of_measurement"] == "V"
    assert cfg["availability_topic"] == "ting/status"
    assert f"homeassistant/binary_sensor/ting_{demo.SERIAL}_outage/config" in topics


def test_metrics_escape():
    b = metrics.Builder()
    b.add("ting_voltage_volts", 1, name='a "b"\\c')
    assert 'name="a \\"b\\"\\\\c"' in b.text()


def test_config_errors():
    with pytest.raises(config.ConfigError):
        config.load({"PORT": "x"})
    with pytest.raises(config.ConfigError):
        config.load({"TZ": "Mars/Base"})
    with pytest.raises(config.ConfigError):
        config.load({"TING_NAMES": "nokey"})
    c = config.load({"NOMINAL_VOLTS": "230"})
    assert c.range_a == (218.5, 241.5) and c.sag_below == 207.0
    assert config.load({}).behind_seconds == 120 and config.load({"BEHIND_SECONDS": "300"}).behind_seconds == 300
    with pytest.raises(config.ConfigError):
        config.load({"BEHIND_SECONDS": "5"})


def test_health_turns_unhealthy_after_ten_minutes_without_a_sample(tmp_path):
    cfg = config.load({"DB_PATH": str(tmp_path / "t.db"), "TOKEN_FILE": str(tmp_path / "token")})
    r = Recorder(cfg)
    try:
        assert r.healthy() == (True, "waiting for the first sample")  # a fresh start never restarts itself
        latest = r.store.latest.setdefault("TNG1", Latest())
        latest.ts_ms = int((time.time() - 540) * 1000)
        assert r.healthy() == (True, "ok")
        latest.ts_ms = int((time.time() - 660) * 1000)
        ok, why = r.healthy()
        assert not ok and why == "no sample for 11 min"
    finally:
        r.store.close()
