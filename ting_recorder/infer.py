"""What the recorder infers from the 4-per-second voltage, beyond what Ting reports.

It reads settled samples (older than SETTLE_MS, so the hub's late, buffered deliveries are in) in device-time order,
from a cursor, and writes `events`:

    sag            voltage below SAG_PERCENT under nominal (108 V at 120 V), from the first sample to the first
                   one back; detail: the lowest voltage and the duration
    swell          voltage above SWELL_PERCENT over nominal (132 V), the same way
    power_cut      a silence of GAP_SECONDS or more that ends with the sensor's restart fingerprint: a Ting runs off
                   the outlet it measures, so it goes dark in a cut and restarts after, and a restart resets its
                   long-window high and low onto the present voltage (high - low < 2.5 V; normally 4-10 V apart)
    sensor_silent  a silence while the recorder was connected and listening, without that fingerprint (the sensor's
                   Wi-Fi or Whisker's cloud)
    not_recorded   a silence while the recorder itself was down or not connected

Ting's own notifications (outages, sags, swells) are kept separately and shown beside these.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from .store import Store

log = logging.getLogger(__name__)

SETTLE_MS = 60_000
SAMPLE_MS = 250  # the sensor reports 4 times a second
RESTART_SPREAD_V = 2.5
MAX_PASS_MS = 6 * 3600 * 1000


@dataclass
class Excursion:
    kind: str
    start_ms: int
    end_ms: int
    extreme: float


@dataclass
class SerialState:
    last_ts: int | None = None
    open: Excursion | None = None


class Inferrer:
    def __init__(self, store: Store, *, sag_below: float, swell_above: float, gap_ms: int) -> None:
        self.store = store
        self.sag_below = sag_below
        self.swell_above = swell_above
        self.gap_ms = gap_ms
        self.states: dict[str, SerialState] = {}

    def run(self, now_ms: int) -> int:
        """Process settled samples up to now - SETTLE_MS. Returns the number of events written."""
        written = 0
        until = now_ms - SETTLE_MS
        for serial in self.store.serials():
            key = f"infer_cursor:{serial}"
            cursor = self.store.get_state(key)
            state = self.states.setdefault(serial, SerialState())
            if cursor is None:
                first = self.store.conn.execute(
                    "SELECT min(ts_ms) t FROM samples WHERE serial = ?", (serial,)).fetchone()["t"]
                if first is None:
                    continue
                start = first
            else:
                start = int(cursor)
                if state.last_ts is None:
                    row = self.store.conn.execute(
                        "SELECT max(ts_ms) t FROM samples WHERE serial = ? AND ts_ms < ? AND voltage IS NOT NULL",
                        (serial, start)).fetchone()
                    state.last_ts = row["t"]
            end = min(until, start + MAX_PASS_MS)
            if end <= start:
                continue
            for row in self.store.conn.execute(
                "SELECT ts_ms, voltage FROM samples WHERE serial = ? AND ts_ms >= ? AND ts_ms < ? "
                "AND voltage IS NOT NULL ORDER BY ts_ms", (serial, start, end)
            ):
                written += self._sample(serial, state, row["ts_ms"], row["voltage"])
            self.store.set_state(key, str(end))
        self.store.conn.commit()
        return written

    def _sample(self, serial: str, st: SerialState, ts: int, volts: float) -> int:
        written = 0
        if st.last_ts is not None and ts - st.last_ts >= self.gap_ms:
            written += self._gap(serial, st.last_ts, ts)
            if st.open is not None:  # an excursion can't be told to continue across a silence
                self._close(serial, st.open)
                written += 1
                st.open = None
        st.last_ts = ts
        kind = "sag" if volts < self.sag_below else "swell" if volts > self.swell_above else None
        if st.open is not None and st.open.kind != kind:
            self._close(serial, st.open)
            written += 1
            st.open = None
        if kind is not None:
            if st.open is None:
                st.open = Excursion(kind, ts, ts, volts)
            st.open.end_ms = ts + SAMPLE_MS  # exclusive: the excursion lasts until the next sample is due
            st.open.extreme = min(st.open.extreme, volts) if kind == "sag" else max(st.open.extreme, volts)
        return written

    def _close(self, serial: str, ex: Excursion) -> None:
        key = "min_volts" if ex.kind == "sag" else "max_volts"
        self.store.add_event(serial, ex.kind, ex.start_ms, ex.end_ms,
                             {key: round(ex.extreme, 2), "seconds": round((ex.end_ms - ex.start_ms) / 1000, 2)})

    def _gap(self, serial: str, start: int, end: int) -> int:
        kind = self.classify_gap(serial, start, end)
        self.store.add_event(serial, kind, start, end, {"seconds": round((end - start) / 1000, 1)})
        log.info("%s: %s of %.0f s", serial, kind, (end - start) / 1000)
        return 1

    def classify_gap(self, serial: str, start: int, end: int) -> str:
        conn = self.store.conn
        # Was the recorder down, or its stream disconnected for a reason other than the sensor's silence?
        rows = conn.execute(
            "SELECT kind, detail FROM sessions WHERE ts_ms > ? AND ts_ms < ? AND (serial = ? OR serial IS NULL)",
            (start, end, serial),
        ).fetchall()
        for r in rows:
            if r["kind"] == "started":
                return "not_recorded"
            if r["kind"] == "disconnected" and json.loads(r["detail"] or "{}").get("reason") != "stale":
                return "not_recorded"
        hilo = conn.execute(
            "SELECT hi, lo FROM hilo WHERE serial = ? AND ts_ms >= ? AND ts_ms <= ? ORDER BY ts_ms LIMIT 1",
            (serial, end, end + 15_000),
        ).fetchone()
        if hilo is not None and hilo["hi"] is not None and hilo["lo"] is not None \
                and hilo["hi"] - hilo["lo"] < RESTART_SPREAD_V:
            return "power_cut"
        return "sensor_silent"
