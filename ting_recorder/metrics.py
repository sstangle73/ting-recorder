"""Prometheus text for /metrics: the newest values, the last whole minute, Ting's REST state, and the recorder's
own health. Meant for a 1-minute scrape; the 4-per-second detail stays in the recorder."""

from __future__ import annotations

import contextlib
import time
from typing import Any

from .rest import HAZARD_STATES

HELP: dict[str, tuple[str, str]] = {
    "ting_voltage_volts": ("gauge", "Newest RMS voltage the sensor reported."),
    "ting_hifi": ("gauge", "Newest Hi-Fi value (Ting's AveragePeaksMax; no documented unit)."),
    "ting_frequency_hertz": ("gauge", "Newest line frequency."),
    "ting_thd_ratio": ("gauge", "Total harmonic distortion as a ratio (0.03 = 3 %), by stat (min, avg, max)."),
    "ting_voltage_rolling_volts": ("gauge", "The sensor's own long-window voltage extreme, by bound (high, low)."),
    "ting_minute_voltage_volts": ("gauge", "The last whole minute's voltage, by stat (min, avg, max)."),
    "ting_minute_hifi": ("gauge", "The last whole minute's Hi-Fi, by stat."),
    "ting_minute_frequency_hertz": ("gauge", "The last whole minute's frequency, by stat."),
    "ting_minute_samples": ("gauge", "Samples in the last whole minute (240 when complete)."),
    "ting_minute_in_range_ratio": ("gauge", "Share of the last whole minute's samples inside ANSI C84.1 Range A."),
    "ting_minute_timestamp_seconds": ("gauge", "Start of the minute the ting_minute_* values describe."),
    "ting_last_sample_timestamp_seconds": ("gauge", "Sensor time of the newest sample."),
    "ting_hazard_state": ("gauge", "Ting's hazard state: -1 unknown, 0 none, 1 learning, 2 reviewed not fire, "
                                   "3 elevated suspicious, 4 utility power-quality hazard, 5 electrical fire hazard."),
    "ting_hazard_level": ("gauge", "Ting's hazard level by kind (efh electrical, ufh utility); absent while none."),
    "ting_fire_detected": ("gauge", "1 while Ting reports a fire condition."),
    "ting_frozen_pipe_detected": ("gauge", "1 while Ting reports a frozen pipe."),
    "ting_outdoor_temperature_celsius": ("gauge", "Outdoor temperature at the site, from Ting."),
    "ting_outage_risk": ("gauge", "Ting's outage risk for the site (the number Ting sends)."),
    "ting_rest_poll_timestamp_seconds": ("gauge", "When the REST state was last read."),
    "ting_notifications_total": ("counter", "Ting notifications stored, by type."),
    "ting_events_total": ("counter", "Events the recorder inferred, by kind."),
    "ting_ongoing_outage": ("gauge", "1 while Ting's latest outage notification has no restore after it."),
    "ting_stream_up": ("gauge", "1 while the live stream for the sensor is connected and subscribed."),
    "ting_stream_connects_total": ("counter", "Stream connection attempts, by result."),
    "ting_stream_ends_total": ("counter", "Stream sessions that ended, by reason."),
    "ting_stream_discarded_total": ("counter", "Frames or readings dropped, by reason."),
    "ting_signin_state": ("gauge", "Sign-in state: 0 ok or not tried yet, 1 backing off, 2 held after a refusal."),
    "ting_signins_total": ("counter", "Sign-ins, by method and result."),
    "ting_samples_written_total": ("counter", "Sample rows written since start."),
    "ting_db_bytes": ("gauge", "Size of the database file."),
    "ting_recorder_info": ("gauge", "Always 1; the version as a label."),
}


def esc(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Builder:
    def __init__(self) -> None:
        self.lines: dict[str, list[str]] = {}

    def add(self, metric: str, value: float | int | None, **labels: Any) -> None:
        if value is None:
            return
        lab = ",".join(f'{k}="{esc(v)}"' for k, v in labels.items())
        self.lines.setdefault(metric, []).append(f"{metric}{{{lab}}} {float(value):.10g}" if lab else
                                                 f"{metric} {float(value):.10g}")

    def text(self) -> str:
        out: list[str] = []
        for name, lines in self.lines.items():
            kind, help_text = HELP.get(name, ("gauge", ""))
            out.append(f"# HELP {name} {help_text}")
            out.append(f"# TYPE {name} {kind}")
            out.extend(lines)
        return "\n".join(out) + "\n"


def render(rec: Any) -> str:
    """`rec` is the running Recorder (main.py)."""
    from . import __version__

    b = Builder()
    b.add("ting_recorder_info", 1, version=__version__)
    sid = rec.identities.state if rec.identities else "no_identity"
    b.add("ting_signin_state", {"backoff": 1, "hold": 2}.get(sid, 0))
    if rec.identities:
        for key, count in sorted(rec.identities.signins.items()):
            method, _, result = key.partition("_")
            b.add("ting_signins_total", count, method=method, result=result)
    b.add("ting_samples_written_total", rec.store.written)
    with contextlib.suppress(OSError):
        b.add("ting_db_bytes", rec.store.path.stat().st_size)
    for serial in sorted(set(rec.serials) | set(rec.store.latest)):
        name = rec.cfg.name_for(serial)
        lab = {"serial": serial, "name": name}
        latest = rec.store.latest.get(serial)
        if latest and latest.ts_ms:
            b.add("ting_voltage_volts", latest.voltage, **lab)
            b.add("ting_hifi", latest.hifi, **lab)
            b.add("ting_frequency_hertz", latest.frequency, **lab)
            for stat, value in zip(("min", "avg", "max"), latest.thd, strict=True):
                b.add("ting_thd_ratio", value, stat=stat, **lab)
            b.add("ting_voltage_rolling_volts", latest.hilo[0], bound="high", **lab)
            b.add("ting_voltage_rolling_volts", latest.hilo[1], bound="low", **lab)
            b.add("ting_last_sample_timestamp_seconds", latest.ts_ms / 1000, **lab)
        minute = rec.last_minute.get(serial)
        if minute:
            for stat in ("min", "avg", "max"):
                b.add("ting_minute_voltage_volts", minute[f"v_{stat}"], stat=stat, **lab)
                b.add("ting_minute_hifi", minute[f"hifi_{stat}"], stat=stat, **lab)
                b.add("ting_minute_frequency_hertz", minute[f"f_{stat}"], stat=stat, **lab)
            b.add("ting_minute_samples", minute["n"], **lab)
            b.add("ting_minute_in_range_ratio", minute["in_range"] / minute["n"] if minute["n"] else None, **lab)
            b.add("ting_minute_timestamp_seconds", minute["minute_ms"] / 1000, **lab)
        st = rec.device_states.get(serial)
        if st is not None:
            b.add("ting_hazard_state", HAZARD_STATES[st.hazard], **lab)
            b.add("ting_hazard_level", st.efh_level, kind="efh", **lab)
            b.add("ting_hazard_level", st.ufh_level, kind="ufh", **lab)
            b.add("ting_fire_detected", None if st.fire is None else int(st.fire), **lab)
            b.add("ting_frozen_pipe_detected", None if st.frozen_pipe is None else int(st.frozen_pipe), **lab)
            b.add("ting_outdoor_temperature_celsius", st.outdoor_c, **lab)
            b.add("ting_outage_risk", st.outage_risk, **lab)
        if rec.last_poll_ms:
            b.add("ting_rest_poll_timestamp_seconds", rec.last_poll_ms / 1000, **lab)
        session = rec.sessions.get(serial)
        if session is not None:
            s = session.status
            b.add("ting_stream_up", int(s.connected), **lab)
            for result, n in sorted(s.connects.items()):
                b.add("ting_stream_connects_total", n, result=result, **lab)
            for reason, n in sorted(s.ends.items()):
                b.add("ting_stream_ends_total", n, reason=reason, **lab)
            for reason, n in sorted(s.discarded.items()):
                b.add("ting_stream_discarded_total", n, reason=reason, **lab)
        b.add("ting_ongoing_outage", int(rec.ongoing_outage.get(serial, False)), **lab)
    for etype, n in sorted(rec.counts.get("notifications", {}).items()):
        b.add("ting_notifications_total", n, type=etype)
    for kind, n in sorted(rec.counts.get("events", {}).items()):
        b.add("ting_events_total", n, kind=kind)
    return b.text()


def stamp() -> float:
    return time.time()
