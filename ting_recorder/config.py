"""Every setting, from the environment. Nothing about any one deployment lives in the code."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo


class ConfigError(ValueError):
    pass


def _int(env: dict[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return value


def _float(env: dict[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, not {raw!r}") from None


def _bool(env: dict[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, not {raw!r}")


def _pairs(env: dict[str, str], name: str) -> dict[str, str]:
    """`a=b,c=d` -> {"a": "b", "c": "d"}."""
    out: dict[str, str] = {}
    for part in env.get(name, "").split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise ConfigError(f"{name}: {part!r} is not key=value")
        out[key.strip()] = value.strip()
    return out


@dataclass(frozen=True)
class Config:
    secrets_dir: Path = Path("/run/secrets/ting")
    db_path: Path = Path("/data/ting.db")
    backup_dir: Path = Path("/data/backups")
    backup_keep: int = 7
    token_file: Path = Path("/data/recorder-token")
    token: str = ""
    port: int = 3004
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    demo: bool = False
    serials: tuple[str, ...] = ()
    names: dict[str, str] = field(default_factory=dict)
    raw_retention_days: int = 30
    stale_seconds: int = 60
    rest_interval: int = 300
    notifications_interval: int = 60
    nominal_volts: float = 120.0
    range_a_pct: float = 5.0
    sag_pct: float = 10.0
    swell_pct: float = 10.0
    gap_seconds: int = 60
    mqtt_url: str = ""
    mqtt_username: str = ""
    mqtt_password_file: Path | None = None
    mqtt_topic_prefix: str = "ting/"
    mqtt_discovery_prefix: str = "homeassistant/"
    cognito_url: str = "https://cognito-idp.us-east-1.amazonaws.com/"
    api_url: str = "https://api.wskr.io"
    hub_url: str = "wss://signalr.api.wskr.io/dataHub"
    log_level: str = "INFO"

    @property
    def range_a(self) -> tuple[float, float]:
        """ANSI C84.1 Range A at the service: nominal +-5 % (114-126 V at 120 V)."""
        d = self.nominal_volts * self.range_a_pct / 100
        return round(self.nominal_volts - d, 3), round(self.nominal_volts + d, 3)

    @property
    def sag_below(self) -> float:
        return round(self.nominal_volts * (1 - self.sag_pct / 100), 3)

    @property
    def swell_above(self) -> float:
        return round(self.nominal_volts * (1 + self.swell_pct / 100), 3)

    def name_for(self, serial: str) -> str:
        return self.names.get(serial, serial)


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    try:
        tz = ZoneInfo(env.get("TZ", "").strip() or "UTC")
    except Exception:
        raise ConfigError(f"TZ {env.get('TZ')!r} is not a time zone name") from None
    mqtt_pw = env.get("MQTT_PASSWORD_FILE", "").strip()
    serials = tuple(s.strip() for s in env.get("TING_SERIALS", "").split(",") if s.strip())
    cfg = Config(
        secrets_dir=Path(env.get("TING_SECRETS_DIR", "/run/secrets/ting")),
        db_path=Path(env.get("DB_PATH", "/data/ting.db")),
        backup_dir=Path(env.get("BACKUP_DIR", "/data/backups")),
        backup_keep=_int(env, "BACKUP_KEEP", 7, 1),
        token_file=Path(env.get("TOKEN_FILE", "/data/recorder-token")),
        token=env.get("RECORDER_TOKEN", "").strip(),
        port=_int(env, "PORT", 3004, 1),
        tz=tz,
        demo=_bool(env, "TING_DEMO"),
        serials=serials,
        names=_pairs(env, "TING_NAMES"),
        raw_retention_days=_int(env, "RAW_RETENTION_DAYS", 30, 1),
        stale_seconds=_int(env, "STALE_SECONDS", 60, 10),
        rest_interval=_int(env, "REST_INTERVAL_SECONDS", 300, 60),
        notifications_interval=_int(env, "NOTIFICATIONS_INTERVAL_SECONDS", 60, 30),
        nominal_volts=_float(env, "NOMINAL_VOLTS", 120.0),
        range_a_pct=_float(env, "RANGE_A_PERCENT", 5.0),
        sag_pct=_float(env, "SAG_PERCENT", 10.0),
        swell_pct=_float(env, "SWELL_PERCENT", 10.0),
        gap_seconds=_int(env, "GAP_SECONDS", 60, 5),
        mqtt_url=env.get("MQTT_URL", "").strip(),
        mqtt_username=env.get("MQTT_USERNAME", "").strip(),
        mqtt_password_file=Path(mqtt_pw) if mqtt_pw else None,
        mqtt_topic_prefix=env.get("MQTT_TOPIC_PREFIX", "ting/").strip() or "ting/",
        mqtt_discovery_prefix=env.get("MQTT_DISCOVERY_PREFIX", "homeassistant/").strip() or "homeassistant/",
        cognito_url=env.get("TING_COGNITO_URL", "").strip() or Config.cognito_url,
        api_url=(env.get("TING_API_URL", "").strip() or Config.api_url).rstrip("/"),
        hub_url=env.get("TING_HUB_URL", "").strip() or Config.hub_url,
        log_level=env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )
    if not 0 < cfg.nominal_volts < 1000:
        raise ConfigError("NOMINAL_VOLTS must be between 0 and 1000")
    return cfg
