"""Optional, publish-only MQTT for Home Assistant. Off when MQTT_URL is unset.

    <prefix>status                         online / offline (retained; offline is also the last will)
    <prefix><serial>/state                 retained JSON, every PUBLISH_EVERY seconds
    <discovery>sensor/ting_<serial>_<key>/config         Home Assistant discovery, on connect and hourly
    <discovery>binary_sensor/ting_<serial>_<key>/config

Failures never touch the recording: the publisher reconnects on its own with back-off.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger(__name__)

PUBLISH_EVERY = 10.0
DISCOVERY_EVERY = 3600.0

SENSORS: tuple[tuple[str, str, str | None, str | None, str | None], ...] = (
    # key, name, unit, device_class, state_class
    ("voltage", "Voltage", "V", "voltage", "measurement"),
    ("frequency", "Frequency", "Hz", "frequency", "measurement"),
    ("thd", "THD", "%", None, "measurement"),
    ("hifi", "Hi-Fi", None, None, "measurement"),
    ("minute_voltage_min", "Voltage, last minute low", "V", "voltage", "measurement"),
    ("minute_voltage_max", "Voltage, last minute high", "V", "voltage", "measurement"),
    ("hazard", "Hazard", None, "enum", None),
    ("outdoor_temperature", "Outdoor temperature", "°C", "temperature", "measurement"),
    ("outage_risk", "Outage risk", None, None, "measurement"),
)
BINARY: tuple[tuple[str, str, str], ...] = (
    ("hazard_active", "Hazard", "safety"),
    ("outage", "Power outage", "problem"),
    ("stream", "Live stream", "connectivity"),
)


def state_payload(rec: Any, serial: str) -> dict[str, Any]:
    latest = rec.store.latest.get(serial)
    minute = rec.last_minute.get(serial) or {}
    st = rec.device_states.get(serial)
    session = rec.sessions.get(serial)
    thd = latest.thd[1] if latest else None
    return {
        "voltage": round(latest.voltage, 2) if latest and latest.voltage is not None else None,
        "frequency": round(latest.frequency, 4) if latest and latest.frequency is not None else None,
        "thd": round(thd * 100, 2) if thd is not None else None,
        "hifi": latest.hifi if latest else None,
        "minute_voltage_min": round(minute["v_min"], 2) if minute.get("v_min") is not None else None,
        "minute_voltage_max": round(minute["v_max"], 2) if minute.get("v_max") is not None else None,
        "hazard": st.hazard if st else "unknown",
        "hazard_active": "ON" if st and st.hazard in ("elevated_suspicious", "power_quality_hazard", "fire_hazard")
        else "OFF",
        "outage": "ON" if rec.ongoing_outage.get(serial) else "OFF",
        "stream": "ON" if session and session.status.connected else "OFF",
        "outdoor_temperature": st.outdoor_c if st else None,
        "outage_risk": st.outage_risk if st else None,
    }


def discovery(prefix: str, discovery_prefix: str, serial: str, name: str) -> list[tuple[str, dict[str, Any]]]:
    device = {"identifiers": [f"ting_{serial}"], "name": f"Ting {name}", "manufacturer": "Whisker Labs",
              "model": "Ting", "via_device": "ting-recorder"}
    common = {"state_topic": f"{prefix}{serial}/state", "availability_topic": f"{prefix}status", "device": device}
    out = []
    for key, label, unit, dclass, sclass in SENSORS:
        cfg = {**common, "name": label, "unique_id": f"ting_{serial}_{key}",
               "value_template": f"{{{{ value_json.{key} }}}}"}
        if unit:
            cfg["unit_of_measurement"] = unit
        if dclass:
            cfg["device_class"] = dclass
        if sclass:
            cfg["state_class"] = sclass
        if key == "hazard":
            cfg["options"] = ["unknown", "no_hazards", "learning", "reviewed_not_fire", "elevated_suspicious",
                              "power_quality_hazard", "fire_hazard"]
        out.append((f"{discovery_prefix}sensor/ting_{serial}_{key}/config", cfg))
    for key, label, dclass in BINARY:
        cfg = {**common, "name": label, "unique_id": f"ting_{serial}_{key}", "device_class": dclass,
               "value_template": f"{{{{ value_json.{key} }}}}", "payload_on": "ON", "payload_off": "OFF"}
        out.append((f"{discovery_prefix}binary_sensor/ting_{serial}_{key}/config", cfg))
    return out


class Publisher:
    def __init__(self, rec: Any) -> None:
        cfg = rec.cfg
        self.rec = rec
        self.url = urlparse(cfg.mqtt_url)
        self.username = cfg.mqtt_username or None
        self.password_file = cfg.mqtt_password_file
        self.prefix = cfg.mqtt_topic_prefix
        self.discovery_prefix = cfg.mqtt_discovery_prefix
        self.connected = False
        self.published = 0

    async def run(self, stop: asyncio.Event) -> None:
        import aiomqtt  # only when MQTT is on

        password = self.password_file.read_text().strip() if self.password_file else None
        will = aiomqtt.Will(f"{self.prefix}status", "offline", qos=1, retain=True)
        backoff = 5.0
        while not stop.is_set():
            try:
                async with aiomqtt.Client(
                    hostname=self.url.hostname or "localhost", port=self.url.port or 1883,
                    username=self.username, password=password, will=will, identifier="ting-recorder",
                ) as client:
                    self.connected, backoff = True, 5.0
                    log.info("MQTT connected")
                    await client.publish(f"{self.prefix}status", "online", qos=1, retain=True)
                    next_discovery = 0.0
                    loop = asyncio.get_running_loop()
                    while not stop.is_set():
                        if loop.time() >= next_discovery:
                            for serial in self.rec.serials:
                                for topic, cfg in discovery(self.prefix, self.discovery_prefix, serial,
                                                            self.rec.cfg.name_for(serial)):
                                    await client.publish(topic, json.dumps(cfg), qos=1, retain=True)
                            next_discovery = loop.time() + DISCOVERY_EVERY
                        for serial in self.rec.serials:
                            await client.publish(f"{self.prefix}{serial}/state",
                                                 json.dumps(state_payload(self.rec, serial)), retain=True)
                            self.published += 1
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(stop.wait(), PUBLISH_EVERY)
                    await client.publish(f"{self.prefix}status", "offline", qos=1, retain=True)
            except Exception as err:  # noqa: BLE001 - aiomqtt.MqttError and socket errors alike
                self.connected = False
                if stop.is_set():
                    return
                log.warning("MQTT: %s; retrying in %.0f s", err, backoff)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), backoff * random.uniform(0.8, 1.2))
                backoff = min(backoff * 2, 300.0)
        self.connected = False
