from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from ting_recorder import queries
from ting_recorder.store import Store

NY = ZoneInfo("America/New_York")
# 2026-11-09 in New York: midnight there is 05:00 UTC.
NY_MIDNIGHT = int(datetime(2026, 11, 9, tzinfo=NY).timestamp() * 1000)


def minute(conn, ts, v, n=240, in_range=240, thd=0.02, f=60.0, hifi=20.0):
    conn.execute("INSERT INTO minutes (serial, minute_ms, v_min, v_max, v_avg, n, in_range, hifi_min, hifi_max, hifi_avg,"
                 " f_min, f_max, f_avg, thd) VALUES ('S', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (ts, v - 1, v + 1, v, n, in_range, hifi, hifi, hifi, f, f, f, thd))


def test_days_start_at_local_midnight_not_utc(tmp_path):
    s = Store(tmp_path / "t.db")
    c = s.conn
    # 23:30 New York on the 8th is 04:30 UTC on the 9th: it belongs to the 8th there.
    minute(c, NY_MIDNIGHT - 30 * 60_000, 118.0, in_range=120)
    minute(c, NY_MIDNIGHT + 60_000, 122.0)
    minute(c, NY_MIDNIGHT + 10 * 3_600_000, 124.0)
    c.execute("INSERT INTO events (serial, kind, start_ms, end_ms, detail) VALUES ('S', 'sag', ?, ?, '{}')",
              (NY_MIDNIGHT - 60_000, NY_MIDNIGHT - 60_000))
    c.commit()
    days = queries.local_days(c, "S", 0, NY_MIDNIGHT + 86_400_000, NY)
    assert [d["day_ms"] for d in days] == [NY_MIDNIGHT - 86_400_000, NY_MIDNIGHT]
    first, second = days
    assert first["v_avg"] == 118.0 and first["in_range"] == 0.5
    assert second["v_min"] == 121.0 and second["v_max"] == 125.0 and second["v_avg"] == 123.0
    q = queries.quality(c, "S", 0, NY_MIDNIGHT + 86_400_000, 120.0, NY)
    assert [r[0] for r in q["daily"]] == [NY_MIDNIGHT - 86_400_000, NY_MIDNIGHT]
    assert q["event_counts"] == {"sag": [(NY_MIDNIGHT - 86_400_000, 1)]}
    assert q["histogram"] == [(118.0, 1), (122.0, 1), (124.0, 1)] and q["bin_volts"] == 0.5
    h = queries.history(c, "S", 0, NY_MIDNIGHT + 86_400_000, NY)
    assert h["resolution"] == "day" and [p[0] for p in h["points"]] == [NY_MIDNIGHT - 86_400_000, NY_MIDNIGHT]


def test_a_day_across_the_clocks_going_back_is_25_hours(tmp_path):
    s = Store(tmp_path / "t.db")
    c = s.conn
    nov1 = int(datetime(2026, 11, 1, tzinfo=NY).timestamp() * 1000)
    for h in range(25):  # 2026-11-01 has 25 hours in New York
        minute(c, nov1 + h * 3_600_000, 120.0)
    c.commit()
    days = queries.local_days(c, "S", 0, nov1 + 30 * 3_600_000, NY)
    assert [d["day_ms"] for d in days] == [nov1]
