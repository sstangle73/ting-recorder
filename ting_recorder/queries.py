"""Read-only SQL for the pages, the API and the CSV export. Each function takes its own read connection."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, tzinfo
from typing import Any

RAW_MAX_MS = 2 * 3600 * 1000  # up to 2 h: every 4-per-second sample
MINUTES_MAX_MS = 3 * 86_400_000  # up to 3 days: one point a minute
HOURLY_MAX_MS = 120 * 86_400_000  # up to 120 days: one an hour; past that, one a day


def live(conn: sqlite3.Connection, serial: str, since_ms: int) -> list[list[Any]]:
    return [list(r) for r in conn.execute(
        "SELECT ts_ms, voltage, hifi, frequency FROM samples WHERE serial = ? AND ts_ms >= ? AND voltage IS NOT NULL "
        "ORDER BY ts_ms", (serial, since_ms))]


def history(conn: sqlite3.Connection, serial: str, start: int, end: int, tz: tzinfo) -> dict[str, Any]:
    span = end - start
    if span <= RAW_MAX_MS:
        rows = conn.execute(
            "SELECT ts_ms, voltage, voltage, voltage, hifi, frequency FROM samples WHERE serial = ? AND ts_ms >= ? "
            "AND ts_ms < ? AND voltage IS NOT NULL ORDER BY ts_ms", (serial, start, end)).fetchall()
        thd = {r[0]: r[1] for r in conn.execute(
            "SELECT ts_ms, tavg FROM thd WHERE serial = ? AND ts_ms >= ? AND ts_ms < ?", (serial, start, end))}
        return {"resolution": "raw", "points": [[*r, None] for r in rows], "thd": sorted(thd.items())}
    if span <= MINUTES_MAX_MS:
        rows = conn.execute(
            "SELECT minute_ms, v_min, v_avg, v_max, hifi_avg, f_avg, thd FROM minutes WHERE serial = ? "
            "AND minute_ms >= ? AND minute_ms < ? ORDER BY minute_ms", (serial, start, end)).fetchall()
        return {"resolution": "minute", "points": [list(r) for r in rows]}
    if span <= HOURLY_MAX_MS:
        rows = conn.execute(
            "SELECT (minute_ms / 3600000) * 3600000 AS b, min(v_min), sum(v_avg * n) / sum(n), max(v_max), "
            "avg(hifi_avg), avg(f_avg), avg(thd) FROM minutes WHERE serial = ? AND minute_ms >= ? AND minute_ms < ? "
            "GROUP BY b ORDER BY b", (serial, start, end)).fetchall()
        return {"resolution": "hour", "points": [list(r) for r in rows]}
    return {"resolution": "day", "points": [[d["day_ms"], d["v_min"], d["v_avg"], d["v_max"], d["hifi_avg"],
                                             d["f_avg"], d["thd"]] for d in local_days(conn, serial, start, end, tz)]}


_SLOT_MS = 900_000  # every UTC offset in use is a whole number of quarter hours


def local_days(conn: sqlite3.Connection, serial: str, start: int, end: int, tz: tzinfo) -> list[dict[str, Any]]:
    """Per-minute figures folded into calendar days in the recorder's time zone, oldest first. SQL sums them per
    quarter hour; Python puts each quarter hour in its local day, so a day starts at local midnight, not UTC's."""
    days: dict[int, list[Any]] = {}
    for r in conn.execute(
        "SELECT (minute_ms / ?) * ? AS q, min(v_min), max(v_max), sum(v_avg * n), sum(n), sum(in_range), sum(thd), "
        "count(thd), min(f_min), max(f_max), sum(f_avg), count(f_avg), sum(hifi_avg), count(hifi_avg) FROM minutes "
        "WHERE serial = ? AND minute_ms >= ? AND minute_ms < ? GROUP BY q",
        (_SLOT_MS, _SLOT_MS, serial, start, end)):
        day = local_day_ms(r[0], tz)
        acc = days.get(day)
        if acc is None:
            days[day] = list(r[1:])
            continue
        for i, v in enumerate(r[1:]):
            if v is None:
                continue
            if acc[i] is None:
                acc[i] = v
            elif i in (0, 7):  # v_min, f_min
                acc[i] = min(acc[i], v)
            elif i in (1, 8):  # v_max, f_max
                acc[i] = max(acc[i], v)
            else:
                acc[i] += v
    out = []
    for day in sorted(days):
        (v_min, v_max, v_sum, n, in_range, thd_sum, thd_n, f_min, f_max, f_sum, f_n, hifi_sum, hifi_n) = days[day]
        out.append({"day_ms": day, "v_min": v_min, "v_max": v_max, "v_avg": v_sum / n if n else None,
                    "in_range": in_range / n if n else None, "thd": thd_sum / thd_n if thd_n else None,
                    "f_min": f_min, "f_max": f_max, "f_avg": f_sum / f_n if f_n else None,
                    "hifi_avg": hifi_sum / hifi_n if hifi_n else None})
    return out


def local_day_ms(ts_ms: int, tz: tzinfo) -> int:
    local = datetime.fromtimestamp(ts_ms / 1000, tz)
    return int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def events(conn: sqlite3.Connection, start: int, end: int, serial: str | None = None) -> list[dict[str, Any]]:
    """The recorder's inferred events and Ting's notifications in one list, newest first."""
    out: list[dict[str, Any]] = []
    args: tuple[Any, ...] = (start, end) + ((serial,) if serial else ())
    filt = " AND serial = ?" if serial else ""
    for r in conn.execute(f"SELECT serial, kind, start_ms, end_ms, detail FROM events WHERE start_ms >= ? "
                          f"AND start_ms < ?{filt}", args):
        out.append({"source": "recorder", "serial": r["serial"], "kind": r["kind"], "start_ms": r["start_ms"],
                    "end_ms": r["end_ms"], "detail": json.loads(r["detail"] or "{}")})
    for r in conn.execute(f"SELECT id, serial, ts_ms, event_type, category, title, message FROM notifications "
                          f"WHERE ts_ms >= ? AND ts_ms < ?{' AND (serial = ? OR serial IS NULL)' if serial else ''}",
                          args):
        out.append({"source": "ting", "serial": r["serial"], "kind": r["event_type"], "start_ms": r["ts_ms"],
                    "end_ms": r["ts_ms"], "detail": {"title": r["title"], "message": r["message"],
                                                     "category": r["category"]}})
    out.sort(key=lambda e: e["start_ms"], reverse=True)
    return out


def quality(conn: sqlite3.Connection, serial: str, start: int, end: int, nominal: float,
            tz: tzinfo) -> dict[str, Any]:
    tot = conn.execute(
        "SELECT sum(n), sum(in_range), min(v_min), max(v_max), sum(v_avg * n) / sum(n), avg(thd), min(f_min), "
        "max(f_max), avg(hifi_avg) FROM minutes WHERE serial = ? AND minute_ms >= ? AND minute_ms < ?",
        (serial, start, end)).fetchone()
    n = tot[0] or 0
    hist: dict[float, int] = {}
    for r in conn.execute(
        "SELECT round(v_avg * 2) / 2 AS b, count(*) FROM minutes WHERE serial = ? AND minute_ms >= ? "
        "AND minute_ms < ? AND v_avg IS NOT NULL GROUP BY b ORDER BY b", (serial, start, end)):
        hist[r[0]] = r[1]
    # [day, v_min, v_max, share in Range A, THD, f_min, f_max, Hi-Fi], days at local midnight
    daily = [[d["day_ms"], d["v_min"], d["v_max"], d["in_range"], d["thd"], d["f_min"], d["f_max"], d["hifi_avg"]]
             for d in local_days(conn, serial, start, end, tz)]
    counts: dict[str, dict[int, int]] = {}
    for kind, ts in conn.execute(
        "SELECT kind, start_ms FROM events WHERE serial = ? AND start_ms >= ? AND start_ms < ?", (serial, start, end)):
        per_day = counts.setdefault(kind, {})
        day = local_day_ms(ts, tz)
        per_day[day] = per_day.get(day, 0) + 1
    return {
        "samples": n,
        "in_range": (tot[1] or 0) / n if n else None,
        "v_min": tot[2], "v_max": tot[3], "v_avg": tot[4], "thd_avg": tot[5],
        "f_min": tot[6], "f_max": tot[7], "hifi_avg": tot[8],
        "nominal": nominal,
        "bin_volts": 0.5,
        "histogram": sorted(hist.items()),
        "daily": daily,
        "event_counts": {k: sorted(v.items()) for k, v in counts.items()},
    }


def counts(conn: sqlite3.Connection) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for table in ("minutes", "thd", "hilo", "device_polls", "notifications", "events", "sessions"):
        out[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608 - fixed names
    first = conn.execute("SELECT min(minute_ms), max(minute_ms) FROM minutes").fetchone()
    out["minutes_first_ms"], out["minutes_last_ms"] = first[0], first[1]
    return out


def sessions(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    return [{"serial": r["serial"], "ts_ms": r["ts_ms"], "kind": r["kind"], "detail": json.loads(r["detail"] or "{}")}
            for r in conn.execute("SELECT serial, ts_ms, kind, detail FROM sessions ORDER BY id DESC LIMIT ?",
                                  (limit,))]


SAMPLES_MAX_MS = 25 * 3_600_000     # a day at a time, 25 hours for the day the clocks go back


def samples_csv_rows(conn: sqlite3.Connection, serial: str, start: int, end: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT ts_ms, voltage, hifi, frequency FROM samples "
                        "WHERE serial = ? AND ts_ms >= ? AND ts_ms < ? ORDER BY ts_ms", (serial, start, end)).fetchall()


def minutes_csv_rows(conn: sqlite3.Connection, serial: str, start: int, end: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT minute_ms, v_min, v_avg, v_max, n, in_range, hifi_min, hifi_avg, hifi_max, f_min, f_avg, f_max, thd "
        "FROM minutes WHERE serial = ? AND minute_ms >= ? AND minute_ms < ? ORDER BY minute_ms",
        (serial, start, end)).fetchall()
