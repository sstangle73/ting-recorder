"""SQLite storage. One writer (the event loop's thread); readers open their own connections (WAL).

Tables:
    samples         every 4-per-second reading: voltage, Hi-Fi, frequency at the sensor's time. Raw is kept
                    RAW_RETENTION_DAYS (30), about 17 MB a day per sensor.
    thd             THD min/avg/max when it changes (or every 60 s)
    hilo            the sensor's long-window high and low when they change
    minutes         per minute: voltage min/max/avg/count and samples inside ANSI Range A, Hi-Fi and frequency
                    min/max/avg, THD. Kept for good.
    device_polls    every REST poll: hazard state, EFH/UFH status and level, fire, frozen pipe, outdoor temperature,
                    outage risk, firmware
    notifications   Ting's own notification history (outages, restores, sags, swells, hazards), by its id
    events          what the recorder inferred: sags, swells, power cuts, silences
    sessions        stream connects and ends, and recorder starts, for telling our gaps from the sensor's
    state           cursors
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .decode import Categorical, Combo

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    serial TEXT NOT NULL, ts_ms INTEGER NOT NULL,
    voltage REAL, hifi REAL, frequency REAL,
    PRIMARY KEY (serial, ts_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS thd (
    serial TEXT NOT NULL, ts_ms INTEGER NOT NULL, tmin REAL, tavg REAL, tmax REAL,
    PRIMARY KEY (serial, ts_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hilo (
    serial TEXT NOT NULL, ts_ms INTEGER NOT NULL, hi REAL, lo REAL,
    PRIMARY KEY (serial, ts_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minutes (
    serial TEXT NOT NULL, minute_ms INTEGER NOT NULL,
    v_min REAL, v_max REAL, v_avg REAL, n INTEGER NOT NULL, in_range INTEGER NOT NULL,
    hifi_min REAL, hifi_max REAL, hifi_avg REAL,
    f_min REAL, f_max REAL, f_avg REAL, thd REAL,
    PRIMARY KEY (serial, minute_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS device_polls (
    serial TEXT NOT NULL, ts_ms INTEGER NOT NULL, hazard TEXT NOT NULL,
    efh_status TEXT, ufh_status TEXT, efh_level REAL, ufh_level REAL,
    fire INTEGER, frozen_pipe INTEGER, outdoor_c REAL, outage_risk REAL, firmware TEXT,
    PRIMARY KEY (serial, ts_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY, serial TEXT, ts_ms INTEGER NOT NULL, event_type TEXT NOT NULL,
    category TEXT, title TEXT, message TEXT, first_seen_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS notifications_ts ON notifications (ts_ms);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, serial TEXT NOT NULL, kind TEXT NOT NULL,
    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '{}',
    UNIQUE (serial, kind, start_ms)
);
CREATE INDEX IF NOT EXISTS events_start ON events (start_ms);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY, serial TEXT, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS sessions_ts ON sessions (ts_ms);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Tables a backup copies; raw samples are left out unless asked (they are most of the file and expire anyway).
CORE_TABLES = ("thd", "hilo", "minutes", "device_polls", "notifications", "events", "sessions", "state")
THD_HEARTBEAT_MS = 60_000


def now_ms() -> int:
    return int(time.time() * 1000)


def connect(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        # The writer lives on the event loop's thread; check_same_thread is off only so a test client's thread can
        # flush it too. Readers always open their own connection.
        conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


@dataclass
class Latest:
    """The newest reading per sensor, kept in memory for /metrics, MQTT and the Live page."""

    ts_ms: int = 0
    voltage: float | None = None
    hifi: float | None = None
    frequency: float | None = None
    thd: tuple[float | None, float | None, float | None] = (None, None, None)
    hilo: tuple[float | None, float | None] = (None, None)


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect(self.path)
        self.conn.executescript(SCHEMA)
        self._pending: dict[tuple[str, int], list[float | None]] = {}
        self._thd_pending: dict[tuple[str, int], dict[str, float]] = {}
        self._thd_last: dict[str, tuple[int, tuple[float | None, ...]]] = {}
        self._hilo_last: dict[str, tuple[float | None, float | None]] = {}
        self.latest: dict[str, Latest] = {}
        self.written = 0
        self._load_last()

    def _load_last(self) -> None:
        for row in self.conn.execute(
            "SELECT h.serial, h.hi, h.lo FROM hilo h JOIN (SELECT serial, max(ts_ms) m FROM hilo GROUP BY serial) x "
            "ON h.serial = x.serial AND h.ts_ms = x.m"
        ):
            self._hilo_last[row["serial"]] = (row["hi"], row["lo"])

    def close(self) -> None:
        self.flush()
        self.conn.close()

    # ---- the stream ------------------------------------------------------------------------------------------

    def add(self, readings: Iterable[Combo | Categorical]) -> None:
        for r in readings:
            latest = self.latest.setdefault(r.serial, Latest())
            if isinstance(r, Combo):
                row = self._pending.setdefault((r.serial, r.ts_ms), [None, None, None])
                row[0], row[1] = r.voltage, r.hifi
                if r.ts_ms >= latest.ts_ms:
                    latest.ts_ms, latest.voltage, latest.hifi = r.ts_ms, r.voltage, r.hifi
                    if r.volt_hi is not None or r.volt_lo is not None:
                        latest.hilo = (r.volt_hi, r.volt_lo)
                if (r.volt_hi, r.volt_lo) != (None, None) and self._hilo_last.get(r.serial) != (r.volt_hi, r.volt_lo):
                    self._hilo_last[r.serial] = (r.volt_hi, r.volt_lo)
                    self.conn.execute("INSERT OR REPLACE INTO hilo VALUES (?,?,?,?)",
                                      (r.serial, r.ts_ms, r.volt_hi, r.volt_lo))
            elif r.name == "frequency":
                row = self._pending.setdefault((r.serial, r.ts_ms), [None, None, None])
                row[2] = r.value
                if r.ts_ms >= latest.ts_ms - 1000:
                    latest.frequency = r.value
            else:
                self._thd_pending.setdefault((r.serial, r.ts_ms), {})[r.name] = r.value

    def flush(self) -> int:
        """Write what has arrived since the last flush. Returns the number of sample rows."""
        rows = [(s, t, v[0], v[1], v[2]) for (s, t), v in self._pending.items()]
        self._pending.clear()
        if rows:
            self.conn.executemany(
                "INSERT INTO samples VALUES (?,?,?,?,?) ON CONFLICT (serial, ts_ms) DO UPDATE SET "
                "voltage = coalesce(excluded.voltage, voltage), hifi = coalesce(excluded.hifi, hifi), "
                "frequency = coalesce(excluded.frequency, frequency)",
                rows,
            )
        for (serial, ts), parts in sorted(self._thd_pending.items(), key=lambda kv: kv[0][1]):
            last_ts, last_vals = self._thd_last.get(serial, (0, (None, None, None)))
            prev = dict(zip(("thdMin", "thdAvg", "thdMax"), last_vals, strict=True))
            prev.update(parts)
            vals = (prev["thdMin"], prev["thdAvg"], prev["thdMax"])
            self.latest.setdefault(serial, Latest()).thd = vals
            if vals != last_vals or ts - last_ts >= THD_HEARTBEAT_MS:
                self.conn.execute("INSERT OR REPLACE INTO thd VALUES (?,?,?,?,?)", (serial, ts, *vals))
                self._thd_last[serial] = (ts, vals)
        self._thd_pending.clear()
        self.conn.commit()
        self.written += len(rows)
        return len(rows)

    # ---- REST and events -------------------------------------------------------------------------------------

    def add_poll(self, serial: str, ts_ms: int, state: Any) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO device_polls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (serial, ts_ms, state.hazard, state.efh_status, state.ufh_status, state.efh_level, state.ufh_level,
             _b(state.fire), _b(state.frozen_pipe), state.outdoor_c, state.outage_risk, state.firmware),
        )
        self.conn.commit()

    def add_notifications(self, notes: Iterable[Any]) -> list[Any]:
        """Store new notifications; return the ones not seen before."""
        new = []
        seen = now_ms()
        for n in notes:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO notifications VALUES (?,?,?,?,?,?,?,?)",
                (n.id, n.serial, n.ts_ms, n.event_type, n.category, n.title, n.message, seen),
            )
            if cur.rowcount:
                new.append(n)
        self.conn.commit()
        return new

    def add_event(self, serial: str, kind: str, start_ms: int, end_ms: int, detail: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO events (serial, kind, start_ms, end_ms, detail) VALUES (?,?,?,?,?) "
            "ON CONFLICT (serial, kind, start_ms) DO UPDATE SET end_ms = excluded.end_ms, detail = excluded.detail",
            (serial, kind, start_ms, end_ms, json.dumps(detail, sort_keys=True)),
        )

    def log_session(self, serial: str | None, kind: str, detail: dict[str, Any] | None = None) -> None:
        self.conn.execute("INSERT INTO sessions (serial, ts_ms, kind, detail) VALUES (?,?,?,?)",
                          (serial, now_ms(), kind, json.dumps(detail or {}, sort_keys=True)))
        self.conn.commit()

    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))

    # ---- rollups ---------------------------------------------------------------------------------------------

    def serials(self) -> list[str]:
        """Every sensor with raw samples (the primary key's first column, so this is cheap)."""
        found, last = [], ""
        while True:
            row = self.conn.execute("SELECT serial FROM samples WHERE serial > ? ORDER BY serial LIMIT 1",
                                    (last,)).fetchone()
            if row is None:
                return found
            last = row["serial"]
            found.append(last)

    def rollup(self, start_ms: int, end_ms: int, range_a: tuple[float, float]) -> int:
        """(Re)compute `minutes` for every minute in [start_ms, end_ms). Returns the number of minute rows."""
        start_ms, end_ms = start_ms - start_ms % 60_000, end_ms - end_ms % 60_000
        if end_ms <= start_ms:
            return 0
        lo, hi = range_a
        rows = []
        for serial in self.serials():  # one primary-key range per sensor: no full scan
            rows += self.conn.execute(
                "SELECT serial, (ts_ms / 60000) * 60000 AS m, min(voltage) v_min, max(voltage) v_max, "
                "avg(voltage) v_avg, count(voltage) n, sum(CASE WHEN voltage BETWEEN ? AND ? THEN 1 ELSE 0 END) "
                "in_range, min(hifi) hifi_min, max(hifi) hifi_max, avg(hifi) hifi_avg, "
                "min(frequency) f_min, max(frequency) f_max, avg(frequency) f_avg "
                "FROM samples WHERE serial = ? AND ts_ms >= ? AND ts_ms < ? GROUP BY m HAVING count(voltage) > 0",
                (lo, hi, serial, start_ms, end_ms),
            ).fetchall()
        thd = self._thd_by_minute(start_ms, end_ms)
        self.conn.executemany(
            "INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(r["serial"], r["m"], r["v_min"], r["v_max"], r["v_avg"], r["n"], r["in_range"], r["hifi_min"],
              r["hifi_max"], r["hifi_avg"], r["f_min"], r["f_max"], r["f_avg"], thd(r["serial"], r["m"]))
             for r in rows],
        )
        self.conn.commit()
        return len(rows)

    def _thd_by_minute(self, start_ms: int, end_ms: int) -> Any:
        """A function (serial, minute) -> the THD average in force at the minute's end."""
        series: dict[str, list[tuple[int, float | None]]] = {}
        for row in self.conn.execute(
            "SELECT serial, ts_ms, tavg FROM thd WHERE ts_ms >= ? AND ts_ms < ? ORDER BY ts_ms", (start_ms, end_ms)
        ):
            series.setdefault(row["serial"], []).append((row["ts_ms"], row["tavg"]))
        before = {
            row["serial"]: row["tavg"]
            for row in self.conn.execute(
                "SELECT t.serial, t.tavg FROM thd t JOIN (SELECT serial, max(ts_ms) m FROM thd WHERE ts_ms < ? "
                "GROUP BY serial) x ON t.serial = x.serial AND t.ts_ms = x.m", (start_ms,)
            )
        }

        def at(serial: str, minute: int) -> float | None:
            value = before.get(serial)
            for ts, v in series.get(serial, ()):
                if ts >= minute + 60_000:
                    break
                value = v
            return value

        return at

    # ---- upkeep ----------------------------------------------------------------------------------------------

    def prune(self, older_than_ms: int, batch: int = 50_000) -> int:
        removed = 0
        for serial in self.serials():
            while True:
                cur = self.conn.execute(  # samples has no rowid: delete by its key range, in batches
                    "DELETE FROM samples WHERE serial = ? AND ts_ms IN "
                    "(SELECT ts_ms FROM samples WHERE serial = ? AND ts_ms < ? ORDER BY ts_ms LIMIT ?)",
                    (serial, serial, older_than_ms, batch),
                )
                self.conn.commit()
                removed += cur.rowcount
                if cur.rowcount < batch:
                    break
        return removed

    def backup(self, directory: Path, keep: int, *, include_raw: bool = False, when: datetime | None = None) -> Path:
        """A consistent copy of the database to `directory`/ting-YYYY-MM-DD.db; keeps the newest `keep`."""
        self.flush()
        directory.mkdir(parents=True, exist_ok=True)
        day = (when or datetime.now(UTC)).strftime("%Y-%m-%d")
        target = directory / f"ting-{day}.db"
        tmp = target.with_suffix(".db.tmp")
        tmp.unlink(missing_ok=True)
        if include_raw:
            self.conn.execute("VACUUM INTO ?", (str(tmp),))
        else:
            out = sqlite3.connect(str(tmp))
            out.executescript(SCHEMA)
            out.close()
            self.conn.execute("ATTACH DATABASE ? AS b", (str(tmp),))
            try:
                for table in CORE_TABLES:
                    self.conn.execute(f"INSERT INTO b.{table} SELECT * FROM main.{table}")  # noqa: S608 - fixed names
                self.conn.commit()
            finally:
                self.conn.execute("DETACH DATABASE b")
        tmp.replace(target)
        for old in sorted(directory.glob("ting-????-??-??.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return target


def _b(value: bool | None) -> int | None:
    return None if value is None else int(value)
