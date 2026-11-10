"""Whisker's REST API (`api.wskr.io`), as the Ting app uses it. Undocumented; every field is optional.

    GET /api/v1/Users/{user_id}                   the account: devices[] with serialNumber, version (firmware),
                                                  siteId, isFire, hasFrozenPipe, fireHazardStatus{efhStatus, ufhStatus,
                                                  learningMode}
    GET /api/v1/Users/{user_id}/conditions        currentTemperatures{siteId}, currentOutageRisks{siteId}, and fresher
                                                  copies of the device hazard fields
    GET /api/v1/Notifications/history/{user_id}   what the app alerts on, about three months deep

Headers: `Authorization: Bearer <access token>`, `x-wl-api-key`. A 401 means the identity is stale (renew once); a
403 or 404 means the account may not use that resource (ask again in an hour, don't renew).

Hazard states, from the community integrations' reading of efhStatus/ufhStatus (EFH = electrical fire hazard in the
house, UFH = utility fire hazard on the grid side):

    no_hazards, learning, reviewed_not_fire, elevated_suspicious, power_quality_hazard, fire_hazard, unknown
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .cognito import Identity
from .decode import parse_time

TIMEOUT = 20.0

HAZARD_STATES: dict[str, int] = {
    "unknown": -1, "no_hazards": 0, "learning": 1, "reviewed_not_fire": 2, "elevated_suspicious": 3,
    "power_quality_hazard": 4, "fire_hazard": 5,
}
HAZARD_WORDS: dict[str, str] = {
    "unknown": "Unknown", "no_hazards": "No hazards", "learning": "Learning your home",
    "reviewed_not_fire": "Reviewed: not a fire hazard", "elevated_suspicious": "Elevated: under review",
    "power_quality_hazard": "Utility power-quality hazard", "fire_hazard": "Electrical fire hazard",
}
_NORMAL = {None, "", "None", "NoHazard", "NoHazards", "Normal"}


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def unauthorized(self) -> bool:
        return self.status == 401

    @property
    def unavailable(self) -> bool:
        return self.status in (403, 404)


class Api:
    def __init__(self, session: aiohttp.ClientSession, base_url: str) -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")

    async def get(self, identity: Identity, path: str) -> Any:
        """GET `path` ({user_id} filled in). The error text never carries the user id or a token."""
        shown = path.replace("{user_id}", "<id>")
        url = self.base_url + path.replace("{user_id}", identity.user_id)
        headers = {"Authorization": f"Bearer {identity.access_token}", "x-wl-api-key": identity.api_key,
                   "Accept": "application/json"}
        try:
            async with self.session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as resp:
                if resp.status != 200:
                    raise ApiError(f"GET {shown}: HTTP {resp.status}", resp.status)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ApiError(f"GET {shown}: {type(err).__name__}") from None

    async def user(self, identity: Identity) -> Any:
        return await self.get(identity, "/api/v1/Users/{user_id}")

    async def conditions(self, identity: Identity) -> Any:
        return await self.get(identity, "/api/v1/Users/{user_id}/conditions")

    async def notifications(self, identity: Identity) -> list[dict[str, Any]]:
        data = await self.get(identity, "/api/v1/Notifications/history/{user_id}")
        if isinstance(data, dict):  # sometimes wrapped
            data = next((v for v in data.values() if isinstance(v, list)), [])
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


@dataclass
class DeviceState:
    serial: str
    firmware: str | None = None
    site_id: str | None = None
    hazard: str = "unknown"
    efh_status: str | None = None
    ufh_status: str | None = None
    efh_level: float | None = None
    ufh_level: float | None = None
    fire: bool | None = None
    frozen_pipe: bool | None = None
    outdoor_c: float | None = None
    outage_risk: float | None = None
    fields: list[str] = field(default_factory=list)

    @property
    def hazard_value(self) -> int:
        return HAZARD_STATES[self.hazard]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _status(h: dict[str, Any], key: str) -> Any:
    s = h.get(key)
    return s.get("status") if isinstance(s, dict) else None


def _level(h: dict[str, Any], key: str) -> float | None:
    s = h.get(key)
    return _num(s.get("level")) if isinstance(s, dict) else None


def hazard_state(device: dict[str, Any]) -> str:
    h = device.get("fireHazardStatus")
    h = h if isinstance(h, dict) else {}
    if not h and "isFire" not in device:
        return "unknown"
    efh, ufh = _status(h, "efhStatus"), _status(h, "ufhStatus")
    if h.get("learningMode") is True:
        return "learning"
    if device.get("isFire") is True or efh in ("PossibleFire", "HazardFound"):
        return "fire_hazard"
    if ufh == "PowerQualityHazard":
        return "power_quality_hazard"
    if efh == "ElevatedSuspicious":
        return "elevated_suspicious"
    if efh == "ReviewedNotFire":
        return "reviewed_not_fire"
    if efh in _NORMAL and ufh in _NORMAL:
        return "no_hazards"
    return "unknown"


def devices(user: Any) -> list[dict[str, Any]]:
    raw = user.get("devices") if isinstance(user, dict) else None
    return [d for d in raw if isinstance(d, dict) and isinstance(d.get("serialNumber"), str)
            and d["serialNumber"]] if isinstance(raw, list) else []


def device_states(user: Any, conditions: Any) -> dict[str, DeviceState]:
    """serial -> what the polls say about it (either reply may be None)."""
    merged: dict[str, dict[str, Any]] = {d["serialNumber"]: dict(d) for d in devices(user)}
    if isinstance(conditions, dict):
        for d in devices(conditions):
            if d["serialNumber"] in merged:
                for key in ("isFire", "hasFrozenPipe", "fireHazardStatus"):
                    if key in d:
                        merged[d["serialNumber"]][key] = d[key]
    temps = conditions.get("currentTemperatures") if isinstance(conditions, dict) else None
    risks = conditions.get("currentOutageRisks") if isinstance(conditions, dict) else None
    out: dict[str, DeviceState] = {}
    for serial, d in merged.items():
        h = d.get("fireHazardStatus") if isinstance(d.get("fireHazardStatus"), dict) else {}
        site = d.get("siteId")
        state = DeviceState(
            serial=serial,
            firmware=str(d["version"]) if d.get("version") else None,
            site_id=str(site) if site is not None else None,
            hazard=hazard_state(d),
            efh_status=_status(h, "efhStatus"),
            ufh_status=_status(h, "ufhStatus"),
            efh_level=_level(h, "efhStatus"),
            ufh_level=_level(h, "ufhStatus"),
            fire=d["isFire"] if isinstance(d.get("isFire"), bool) else None,
            frozen_pipe=d["hasFrozenPipe"] if isinstance(d.get("hasFrozenPipe"), bool) else None,
            fields=sorted(d.keys()),
        )
        if site is not None:
            if isinstance(temps, dict):
                state.outdoor_c = _num(temps.get(str(site), temps.get(site)))
            if isinstance(risks, dict):
                risk = risks.get(str(site), risks.get(site))
                if isinstance(risk, dict):
                    risk = next((risk[k] for k in ("level", "risk", "value") if k in risk), None)
                state.outage_risk = _num(risk)
        out[serial] = state
    return out


@dataclass(frozen=True)
class Notification:
    id: str
    serial: str | None
    ts_ms: int
    event_type: str
    category: str | None
    title: str | None
    message: str | None


def notification(rec: dict[str, Any]) -> Notification | None:
    """One notification record, or None when it has no id or no usable time.

    eventTimestampUtc is a 0001-01-01 placeholder in practice; eventTimestampLocal carries its UTC offset and is the
    real event time. sentUtc is the fallback.
    """
    rid = rec.get("id")
    if rid is None or rid == "":
        return None
    ts = None
    for key in ("eventTimestampLocal", "eventTimestampUtc", "sentUtc"):
        t = parse_time(rec.get(key))
        if t is not None and t > 946684800000:  # after 2000: skips the 0001-01-01 placeholder
            ts = t
            break
    if ts is None:
        return None

    def text(key: str) -> str | None:
        v = rec.get(key)
        return str(v)[:500] if v not in (None, "") else None

    return Notification(str(rid), text("serialNumber"), ts, text("eventType") or "Unknown", text("eventCategory"),
                        text("title"), text("message"))
