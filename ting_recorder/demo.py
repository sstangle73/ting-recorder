"""A synthetic Ting for the demo, the tests and the screenshots: no account, no network.

seed() writes a year of minute rollups, the last day of raw 4-per-second samples, some THD and Hi/Lo history,
Ting-style notifications and a few inferred events. stream() then feeds a live 4-per-second signal into the store.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from typing import Any

from .decode import Categorical, Combo
from .rest import DeviceState
from .store import Store

SERIAL = "TNG0DEMO01"
DAY_MS = 86_400_000


def volts_at(ts_ms: int, rnd: random.Random) -> float:
    """A house voltage: 121 V, lower in the evening peak, a slow seasonal drift and some noise."""
    hour = (ts_ms / 3_600_000 - 5) % 24
    day = ts_ms / DAY_MS
    evening = -1.6 * math.exp(-((hour - 18.5) ** 2) / 6)
    morning = -0.7 * math.exp(-((hour - 7.5) ** 2) / 3)
    season = 0.8 * math.sin(2 * math.pi * day / 365)
    return 121.2 + evening + morning + season + rnd.gauss(0, 0.25)


def seed(store: Store, cfg: Any, now_ms: int | None = None, *, days: int = 365, raw_hours: int = 24) -> None:
    now = (now_ms or int(time.time() * 1000)) // 60_000 * 60_000
    rnd = random.Random(7)
    lo, hi = cfg.range_a
    start = now - days * DAY_MS
    rows = []
    for m in range(start, now - raw_hours * 3_600_000, 60_000):
        v = volts_at(m, rnd)
        spread = abs(rnd.gauss(0.6, 0.2))
        hifi = max(1.0, 18 + 6 * math.sin(m / 3_600_000) + rnd.gauss(0, 3))
        f = 60 + rnd.gauss(0, 0.008)
        rows.append((SERIAL, m, v - spread, v + spread, v, 240, 240 if lo <= v - spread and v + spread <= hi else 200,
                     hifi - 4, hifi + 9, hifi, f - 0.01, f + 0.01, f, 0.045 + 0.01 * math.sin(m / DAY_MS)))
    store.conn.executemany("INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    batch: list[Any] = []
    for ts in range(now - raw_hours * 3_600_000, now, 250):
        v = volts_at(ts, rnd) + rnd.gauss(0, 0.15)
        if (ts // 60_000) % 997 == 0 and (ts // 250) % 240 < 6:
            v -= 14  # a short sag now and then
        batch.append(Combo(SERIAL, ts, round(v, 3), float(max(1, round(18 + rnd.gauss(0, 4)))), 124.6, 118.3))
        batch.append(Categorical(SERIAL, ts, "frequency", round(60 + rnd.gauss(0, 0.006), 5)))
        if ts % 30_000 == 0:
            avg = round(0.045 + rnd.gauss(0, 0.002), 4)
            batch += [Categorical(SERIAL, ts, "thdMin", avg - 0.004), Categorical(SERIAL, ts, "thdAvg", avg),
                      Categorical(SERIAL, ts, "thdMax", avg + 0.006)]
        if len(batch) > 20_000:
            store.add(batch)
            store.flush()
            batch = []
    store.add(batch)
    store.flush()
    store.rollup(now - raw_hours * 3_600_000, now, cfg.range_a)
    notes = [
        ("demo-1", now - 40 * DAY_MS + 3_600_000 * 2, "PowerOutage", "Power outage", "Your home lost power."),
        ("demo-2", now - 40 * DAY_MS + 3_600_000 * 3, "PowerRestored", "Power restored", "Power is back."),
        ("demo-3", now - 12 * DAY_MS, "Sag", "Voltage sag", "A brief voltage sag was detected."),
        ("demo-4", now - 3 * DAY_MS, "Swell", "Voltage swell", "A brief voltage swell was detected."),
    ]
    store.conn.executemany(
        "INSERT OR IGNORE INTO notifications VALUES (?,?,?,?,?,?,?,?)",
        [(i, SERIAL, ts, t, "Power", title, msg, ts) for i, ts, t, title, msg in notes],
    )
    for kind, start_ms, secs, detail in (
        ("power_cut", now - 40 * DAY_MS + 3_600_000 * 2, 3600, {}),
        ("sensor_silent", now - 9 * DAY_MS, 140, {}),
        ("sag", now - 12 * DAY_MS, 1.5, {"min_volts": 101.4}),
        ("swell", now - 3 * DAY_MS, 0.75, {"max_volts": 133.1}),
    ):
        store.add_event(SERIAL, kind, start_ms, start_ms + int(secs * 1000), {"seconds": secs, **detail})
    store.set_state("rollup_cursor", str(now))
    store.set_state(f"infer_cursor:{SERIAL}", str(now - 120_000))
    store.conn.commit()
    store.log_session(SERIAL, "connected", json.loads('{"elements": ["ComboBinaryData"]}'))


def seed_if_empty(store: Store, cfg: Any) -> None:
    if store.conn.execute("SELECT 1 FROM minutes LIMIT 1").fetchone() is None:
        seed(store, cfg)


def device_states(serials: list[str]) -> dict[str, DeviceState]:
    return {s: DeviceState(serial=s, firmware="SparkFault demo", hazard="no_hazards", fire=False, frozen_pipe=False,
                           outdoor_c=6.5, outage_risk=4.0) for s in serials}


async def stream(rec: Any) -> None:
    """A live 4-per-second signal for the demo."""
    rnd = random.Random()
    while not rec.stop.is_set():
        ts = int(time.time() * 4) * 250
        readings: list[Any] = []
        for serial in rec.serials:
            v = volts_at(ts, rnd) + rnd.gauss(0, 0.15)
            readings.append(Combo(serial, ts, round(v, 3), float(max(1, round(18 + rnd.gauss(0, 4)))), 124.6, 118.3))
            readings.append(Categorical(serial, ts, "frequency", round(60 + rnd.gauss(0, 0.006), 5)))
            if ts % 30_000 == 0:
                avg = round(0.045 + rnd.gauss(0, 0.002), 4)
                readings += [Categorical(serial, ts, "thdMin", avg - 0.004), Categorical(serial, ts, "thdAvg", avg),
                             Categorical(serial, ts, "thdMax", avg + 0.006)]
        rec.store.add(readings)
        await asyncio.sleep(0.25 - (time.time() % 0.25))
