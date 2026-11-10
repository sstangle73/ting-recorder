from __future__ import annotations

import json

from ting_recorder.decode import Categorical, Combo
from ting_recorder.infer import SETTLE_MS, Inferrer
from ting_recorder.store import Store, connect

T0 = 1_794_225_600_000  # 2026-11-09 12:00 UTC, a whole minute
RANGE_A = (114.0, 126.0)


def fill(store, start, seconds, volts=121.0, serial="TNG1", hi=124.0, lo=118.0):
    rows = []
    for i in range(seconds * 4):
        ts = start + i * 250
        v = volts(ts) if callable(volts) else volts
        rows += [Combo(serial, ts, v, 20.0, hi, lo), Categorical(serial, ts, "frequency", 60.001)]
    store.add(rows)
    store.flush()


def test_merge_frequency_and_combo_out_of_order(tmp_path):
    s = Store(tmp_path / "t.db")
    s.add([Categorical("TNG1", T0, "frequency", 59.99)])
    s.flush()
    s.add([Combo("TNG1", T0, 120.5, 12.0, None, None)])
    s.flush()
    row = s.conn.execute("SELECT voltage, hifi, frequency FROM samples").fetchone()
    assert tuple(row) == (120.5, 12.0, 59.99)
    assert s.latest["TNG1"].voltage == 120.5


def test_thd_stored_on_change_or_heartbeat(tmp_path):
    s = Store(tmp_path / "t.db")
    for i in range(10):  # the live path repeats the same THD 4 a second
        s.add([Categorical("TNG1", T0 + i * 250, "thdAvg", 0.04)])
    s.flush()
    s.add([Categorical("TNG1", T0 + 61_000, "thdAvg", 0.04)])
    s.add([Categorical("TNG1", T0 + 62_000, "thdAvg", 0.05)])
    s.flush()
    assert [r[0] for r in s.conn.execute("SELECT ts_ms FROM thd ORDER BY ts_ms")] == [T0, T0 + 61_000, T0 + 62_000]


def test_hilo_only_on_change(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 5)
    s.add([Combo("TNG1", T0 + 9000, 121, 1, 121.5, 120.0)])
    s.flush()
    assert s.conn.execute("SELECT count(*) FROM hilo").fetchone()[0] == 2


def test_rollup_minutes(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 120, volts=lambda ts: 127.0 if ts < T0 + 15_000 else 121.0)
    assert s.rollup(T0, T0 + 120_000, RANGE_A) == 2
    m = s.conn.execute("SELECT * FROM minutes ORDER BY minute_ms").fetchall()
    assert m[0]["n"] == 240 and m[0]["in_range"] == 180 and m[0]["v_max"] == 127.0
    assert m[1]["in_range"] == 240 and abs(m[1]["f_avg"] - 60.001) < 1e-9
    assert s.rollup(T0, T0 + 120_000, RANGE_A) == 2  # idempotent


def test_prune_and_backup(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 30)
    fill(s, T0 + 3_600_000, 30)
    s.rollup(T0, T0 + 7_200_000, RANGE_A)
    assert s.prune(T0 + 1_800_000, batch=7) == 120
    assert s.conn.execute("SELECT count(*) FROM samples").fetchone()[0] == 120
    target = s.backup(tmp_path / "b", keep=2)
    b = connect(target, readonly=True)
    assert b.execute("SELECT count(*) FROM minutes").fetchone()[0] == 2
    assert b.execute("SELECT count(*) FROM samples").fetchone()[0] == 0  # raw left out by default
    b.close()


def test_backup_keeps_newest(tmp_path):
    from datetime import UTC, datetime

    s = Store(tmp_path / "t.db")
    for day in (1, 2, 3, 4):
        s.backup(tmp_path / "b", keep=2, when=datetime(2026, 11, day, tzinfo=UTC))
    assert sorted(p.name for p in (tmp_path / "b").glob("*.db")) == ["ting-2026-11-03.db", "ting-2026-11-04.db"]


def inferrer(s):
    return Inferrer(s, sag_below=108.0, swell_above=132.0, gap_ms=60_000)


def test_sag_and_swell(tmp_path):
    s = Store(tmp_path / "t.db")

    def volts(ts):
        if T0 + 10_000 <= ts < T0 + 11_000:
            return 100.0
        if T0 + 20_000 <= ts < T0 + 20_500:
            return 135.0
        return 121.0

    fill(s, T0, 40, volts=volts)
    assert inferrer(s).run(T0 + 40_000 + SETTLE_MS) == 2
    ev = {r["kind"]: (r["start_ms"], r["end_ms"], json.loads(r["detail"])) for r in s.conn.execute("SELECT * FROM events")}
    assert ev["sag"][0] == T0 + 10_000 and ev["sag"][2]["min_volts"] == 100.0 and ev["sag"][2]["seconds"] == 1.0
    assert ev["swell"][2]["max_volts"] == 135.0


def test_gap_with_restart_fingerprint_is_a_power_cut(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 10)
    fill(s, T0 + 10_000 + 300_000, 10, hi=121.2, lo=120.4)  # restarted: high and low collapsed
    inf = inferrer(s)
    inf.run(T0 + 400_000 + SETTLE_MS)
    assert [r["kind"] for r in s.conn.execute("SELECT kind FROM events")] == ["power_cut"]


def test_gap_without_fingerprint_and_gap_while_down(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 10)
    fill(s, T0 + 100_000, 10)
    s.conn.execute("INSERT INTO sessions (serial, ts_ms, kind, detail) VALUES (NULL, ?, 'started', '{}')",
                   (T0 + 200_000,))
    fill(s, T0 + 300_000, 10)
    inferrer(s).run(T0 + 400_000 + SETTLE_MS)
    assert [r["kind"] for r in s.conn.execute("SELECT kind FROM events ORDER BY start_ms")] == \
        ["sensor_silent", "not_recorded"]


def test_inference_resumes_from_cursor(tmp_path):
    s = Store(tmp_path / "t.db")
    fill(s, T0, 10)
    inferrer(s).run(T0 + 5_000 + SETTLE_MS)
    fill(s, T0 + 200_000, 10)
    inferrer(s).run(T0 + 300_000 + SETTLE_MS)  # a fresh Inferrer, as after a restart
    assert [r["kind"] for r in s.conn.execute("SELECT kind FROM events")] == ["sensor_silent"]
