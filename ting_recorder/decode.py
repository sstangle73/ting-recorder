"""Hub invocations to readings, at the sensor's own time.

updateComboBinaryData (DataElement ComboBinaryData, 4 a second): args[0] is a map, sometimes a MessagePack blob of
one: Voltage (RMS volts), VoltageHi and VoltageLo (the sensor's own long-window high and low, not per sample),
AveragePeaksMax (Ting's "Hi-Fi"), DataTimeUtc (the sample time).

updateGraphMultiCategorical (frequency 4 a second, thdMin/thdAvg/thdMax about every 30 s): args[0] is a list of
{Category, Value (a number in a string), ObsTime}. THD is a ratio (0.03 = 3 %).

updateGraphMulti repeats the categorical data and is ignored. Field names are read by key, never by position.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import msgpack

COMBO_TARGET = "updateComboBinaryData"
CATEGORICAL_TARGET = "updateGraphMultiCategorical"
IGNORED_TARGETS = frozenset({"updateGraphMulti"})
COMBO_ELEMENT = "ComboBinaryData"
CATEGORIES = ("frequency", "thdMin", "thdAvg", "thdMax")
ELEMENTS = (COMBO_ELEMENT, *CATEGORIES)


@dataclass(frozen=True, slots=True)
class Combo:
    serial: str
    ts_ms: int
    voltage: float
    hifi: float | None
    volt_hi: float | None
    volt_lo: float | None


@dataclass(frozen=True, slots=True)
class Categorical:
    serial: str
    ts_ms: int
    name: str
    value: float


class Discarded(Exception):
    pass


def to_ms(when: datetime) -> int:
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return round(when.timestamp() * 1000)


def parse_time(value: Any) -> int | None:
    """Milliseconds since the epoch from a datetime, a MessagePack timestamp or an ISO string (.NET's 7 digits too)."""
    if isinstance(value, datetime):
        return to_ms(value)
    if isinstance(value, msgpack.Timestamp):
        return value.to_unix_nano() // 1_000_000
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        if "." in text:
            head, rest = text.split(".", 1)
            digits = len(rest) - len(rest.lstrip("0123456789"))
            text = f"{head}.{rest[:digits][:6].ljust(6, '0')}{rest[digits:]}"
        try:
            return to_ms(datetime.fromisoformat(text))
        except ValueError:
            return None
    return None


def number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _map(arg: Any) -> dict[str, Any]:
    if isinstance(arg, (bytes, bytearray)):
        try:
            arg = msgpack.unpackb(bytes(arg), raw=False, timestamp=3, strict_map_key=False)
        except Exception:  # noqa: BLE001
            raise Discarded("combo blob not MessagePack") from None
    if isinstance(arg, dict) and isinstance(arg.get("msgpack"), dict):
        arg = arg["msgpack"]
    if not isinstance(arg, dict):
        raise Discarded("combo payload not a map")
    return arg


def combo(serial: str, args: list[Any]) -> Combo:
    if not args:
        raise Discarded("combo without arguments")
    m = _map(args[0])
    ts = parse_time(m.get("DataTimeUtc"))
    if ts is None:
        raise Discarded("combo without a time")
    voltage = number(m.get("Voltage"))
    if voltage is None or not 0 < voltage <= 400:
        raise Discarded("combo voltage missing or out of range")
    return Combo(serial, ts, voltage, number(m.get("AveragePeaksMax")),
                 number(m.get("VoltageHi")), number(m.get("VoltageLo")))


def categorical(serial: str, args: list[Any]) -> list[Categorical]:
    if not args or not isinstance(args[0], list):
        raise Discarded("categorical payload not a list")
    out: list[Categorical] = []
    for rec in args[0]:
        if not isinstance(rec, dict) or rec.get("Category") not in CATEGORIES:
            continue
        ts = parse_time(rec.get("ObsTime"))
        value = number(rec.get("Value"))
        if ts is None or value is None:
            continue
        if rec["Category"] == "frequency" and not 40 <= value <= 70:
            continue
        if rec["Category"] != "frequency" and not 0 <= value <= 1:
            continue
        out.append(Categorical(serial, ts, rec["Category"], value))
    return out


def readings(serial: str, target: str, args: list[Any]) -> list[Combo | Categorical]:
    """The readings in one invocation (an empty list for targets we don't use). Raises Discarded."""
    if target == COMBO_TARGET:
        return [combo(serial, args)]
    if target == CATEGORICAL_TARGET:
        return list(categorical(serial, args))
    return []
