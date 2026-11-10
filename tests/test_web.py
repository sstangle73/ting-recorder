from __future__ import annotations

import re
import time

import pytest
from fastapi.testclient import TestClient

from ting_recorder import auth, config, demo, metrics, mqtt
from ting_recorder.main import Recorder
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
