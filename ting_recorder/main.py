"""The recorder: sign-in, one stream per sensor, the REST polls, storage, rollups, inference, daily upkeep, MQTT and
the web server, all in one asyncio loop."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import time
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from . import __version__, auth, config, demo, rest
from .cognito import Client
from .hub import HubSession
from .identity import Credentials, IdentityManager, Unavailable
from .infer import Inferrer
from .store import Store, now_ms

log = logging.getLogger("ting_recorder")

FLUSH_EVERY = 1.0
ROLLUP_EVERY = 30.0
ROLLUP_LAG_MS = 20_000
ROLLUP_REDO_MS = 3 * 60_000
ROLLUP_MAX_MS = 24 * 3600 * 1000
DEVICES_EVERY = 3600.0
OUTAGE_START = {"PowerOutage", "CommunityPowerOutage"}
OUTAGE_END = {"PowerRestored", "PowerOrInternetRestored", "PowerOutageAndRestored", "Sag", "Swell"}
BACKUP_AT = (3, 20)
PRUNE_AT = (3, 50)


class Recorder:
    def __init__(self, cfg: config.Config) -> None:
        self.cfg = cfg
        self.started_ms = now_ms()
        self.store = Store(cfg.db_path)
        self.inferrer = Inferrer(self.store, sag_below=cfg.sag_below, swell_above=cfg.swell_above,
                                 gap_ms=cfg.gap_seconds * 1000)
        self.identities: IdentityManager | None = None
        self.api: rest.Api | None = None
        self.sessions: dict[str, HubSession] = {}
        self.serials: list[str] = list(cfg.serials)
        self.device_states: dict[str, rest.DeviceState] = {}
        self.last_poll_ms = 0
        self.last_notifications_ms = 0
        self.last_minute: dict[str, dict[str, Any]] = {}
        self.ongoing_outage: dict[str, bool] = {}
        self.counts: dict[str, dict[str, int]] = {}
        self.last_backup: str | None = None
        self.last_prune: str | None = None
        self.rest_errors: dict[str, str] = {}
        self.mqtt: Any = None
        self.stop = asyncio.Event()
        self._http: aiohttp.ClientSession | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self.device_names: dict[str, str] = {}

    def name_for(self, serial: str) -> str:
        """TING_NAMES first, then the name the sensor has in the Ting app, then its serial."""
        return self.cfg.names.get(serial) or self.device_names.get(serial) or serial

    # ---- lifecycle -------------------------------------------------------------------------------------------

    async def start(self) -> None:
        self.store.log_session(None, "started", {"version": __version__})
        self._refresh_counts()
        self._refresh_minutes()
        self._tasks += [asyncio.create_task(self._loop(self._flush, FLUSH_EVERY), name="flush"),
                        asyncio.create_task(self._loop(self._rollup, ROLLUP_EVERY), name="rollup"),
                        asyncio.create_task(self._daily(BACKUP_AT, self.backup), name="backup"),
                        asyncio.create_task(self._daily(PRUNE_AT, self.prune), name="prune")]
        if self.cfg.demo:
            if not self.serials:
                self.serials = [demo.SERIAL]
            demo.seed_if_empty(self.store, self.cfg)
            self.device_states = demo.device_states(self.serials)
            self.last_poll_ms = now_ms()
            self._tasks.append(asyncio.create_task(demo.stream(self), name="demo"))
        else:
            self._http = aiohttp.ClientSession(headers={"User-Agent": f"ting-recorder/{__version__}"})
            cognito = Client(self._http, self.cfg.cognito_url)
            self.identities = IdentityManager(Credentials(self.cfg.secrets_dir), cognito.sign_in, cognito.refresh)
            self.api = rest.Api(self._http, self.cfg.api_url)
            self._tasks += [asyncio.create_task(self.identities.watch(self.stop), name="credentials"),
                            asyncio.create_task(self._devices_loop(), name="devices"),
                            asyncio.create_task(self._rest_loop(self._poll_rest, self.cfg.rest_interval, "user"),
                                                name="rest"),
                            asyncio.create_task(self._rest_loop(self._poll_notifications,
                                                                self.cfg.notifications_interval, "notifications"),
                                                name="notifications")]
        if self.cfg.mqtt_url:
            from .mqtt import Publisher

            self.mqtt = Publisher(self)
            self._tasks.append(asyncio.create_task(self.mqtt.run(self.stop), name="mqtt"))

    async def close(self) -> None:
        self.stop.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, *(s.task for s in self.sessions.values() if hasattr(s, "task")),
                             return_exceptions=True)
        if self._http is not None:
            await self._http.close()
        self.store.log_session(None, "stopped")
        self.store.close()

    async def _loop(self, fn: Any, every: float) -> None:
        while not self.stop.is_set():
            try:
                await fn()
            except Exception:  # noqa: BLE001
                log.exception("%s failed", getattr(fn, "__name__", fn))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), every)

    async def _rest_loop(self, fn: Any, every: float, key: str) -> None:
        """Like _loop, but after a poll that failed for want of a sign-in, the next sign-in wakes it at once."""
        while not self.stop.is_set():
            try:
                await fn()
            except Exception:  # noqa: BLE001
                log.exception("%s failed", getattr(fn, "__name__", fn))
            assert self.identities is not None
            waits = [asyncio.create_task(self.stop.wait())]
            if key in self.rest_errors:
                waits.append(asyncio.create_task(self.identities.wait(every)))
            done, pending = await asyncio.wait(waits, timeout=every, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()

    async def _daily(self, at: tuple[int, int], fn: Any) -> None:
        while not self.stop.is_set():
            now = datetime.now(self.cfg.tz)
            nxt = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), (nxt - now).total_seconds())
            if self.stop.is_set():
                return
            try:
                await fn()
            except Exception:  # noqa: BLE001
                log.exception("daily job failed")

    # ---- the stream ------------------------------------------------------------------------------------------

    def on_frame(self, serial: str, readings: list[Any], arrival: float) -> None:
        self.store.add(readings)

    def on_event(self, serial: str, kind: str, detail: dict[str, Any]) -> None:
        if kind in ("connected", "disconnected"):
            self.store.log_session(serial, kind, detail)

    async def _devices_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self._discover()
            except Unavailable as err:
                log.info("device list waits for the sign-in: %s", err)
                assert self.identities is not None
                await self.identities.wait(min(err.retry_in, 300))
                continue
            except rest.ApiError as err:
                log.warning("device list: %s", err)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), DEVICES_EVERY if self.sessions else 60)

    async def _discover(self) -> None:
        assert self.api is not None and self._http is not None and self.identities is not None
        user = await self._get(self.api.user)
        found = [d["serialNumber"] for d in rest.devices(user)]
        for d in rest.devices(user):
            if isinstance(d.get("name"), str) and d["name"].strip():
                self.device_names[d["serialNumber"]] = d["name"].strip()
        wanted = [s for s in found if not self.cfg.serials or s in self.cfg.serials]
        if self.cfg.serials:
            for s in self.cfg.serials:
                if s not in found:
                    log.warning("TING_SERIALS names %s, which the account doesn't list", s)
        self.serials = sorted(set(self.serials) | set(wanted))
        for serial in wanted:
            if serial not in self.sessions:
                session = HubSession(self._http, serial, self.identities, self.on_frame, url=self.cfg.hub_url,
                                     stale=self.cfg.stale_seconds, on_event=self.on_event)
                session.task = asyncio.create_task(session.run(self.stop), name=f"hub {serial}")  # type: ignore[attr-defined]
                self.sessions[serial] = session
                log.info("streaming %s (%s)", serial, self.name_for(serial))

    async def _get(self, call: Any) -> Any:
        """One REST call with the identity in use; on 401 renew once and try again."""
        assert self.identities is not None
        identity = await self.identities.get()
        try:
            return await call(identity)
        except rest.ApiError as err:
            if not err.unauthorized:
                raise
        identity = await self.identities.get(refused=identity)
        return await call(identity)

    # ---- REST ------------------------------------------------------------------------------------------------

    async def _poll_rest(self) -> None:
        assert self.api is not None
        try:
            user = await self._get(self.api.user)
        except (Unavailable, rest.ApiError) as err:
            self.rest_errors["user"] = str(err)
            return
        conditions = None
        try:
            conditions = await self._get(self.api.conditions)
            self.rest_errors.pop("conditions", None)
        except (Unavailable, rest.ApiError) as err:
            self.rest_errors["conditions"] = str(err)
        self.rest_errors.pop("user", None)
        ts = now_ms()
        states = rest.device_states(user, conditions)
        for serial, state in states.items():
            if self.serials and serial not in self.serials:
                continue
            old = self.device_states.get(serial)
            if old is not None and old.hazard != state.hazard:
                log.warning("%s: hazard state %s -> %s", serial, old.hazard, state.hazard)
            self.device_states[serial] = state
            self.store.add_poll(serial, ts, state)
        self.last_poll_ms = ts

    async def _poll_notifications(self) -> None:
        assert self.api is not None
        try:
            records = await self._get(self.api.notifications)
        except (Unavailable, rest.ApiError) as err:
            self.rest_errors["notifications"] = str(err)
            return
        self.rest_errors.pop("notifications", None)
        notes = [n for n in (rest.notification(r) for r in records) if n is not None]
        for n in self.store.add_notifications(notes):
            log.info("Ting notification: %s at %s", n.event_type,
                     datetime.fromtimestamp(n.ts_ms / 1000, self.cfg.tz).isoformat(timespec="seconds"))
        self.last_notifications_ms = now_ms()
        self._refresh_outages()
        self._refresh_counts()

    def _refresh_outages(self) -> None:
        latest: dict[str, tuple[int, str]] = {}
        kinds = tuple(sorted(OUTAGE_START | OUTAGE_END))
        marks = ",".join("?" * len(kinds))
        for row in self.store.conn.execute(
            f"SELECT serial, ts_ms, event_type FROM notifications WHERE event_type IN ({marks}) ORDER BY ts_ms", kinds
        ):
            for serial in ([row["serial"]] if row["serial"] else self.serials):
                latest[serial] = (row["ts_ms"], row["event_type"])
        self.ongoing_outage = {s: latest.get(s, (0, ""))[1] in OUTAGE_START for s in self.serials}

    # ---- rollups, inference, upkeep ---------------------------------------------------------------------------

    async def _flush(self) -> None:
        self.store.flush()

    async def _rollup(self) -> None:
        end = now_ms() - ROLLUP_LAG_MS
        cursor = self.store.get_state("rollup_cursor")
        if cursor is None:
            first = None
            for serial in self.store.serials():
                t = self.store.conn.execute("SELECT min(ts_ms) t FROM samples WHERE serial = ?",
                                            (serial,)).fetchone()["t"]
                first = t if first is None else min(first, t)
            start = first if first is not None else end
        else:
            start = int(cursor) - ROLLUP_REDO_MS
        end = min(end, start + ROLLUP_MAX_MS)
        self.store.rollup(start, end, self.cfg.range_a)
        self.store.set_state("rollup_cursor", str(end - end % 60_000))
        if self.inferrer.run(now_ms()):
            self._refresh_counts()
        self._refresh_minutes()

    def _refresh_minutes(self) -> None:
        for row in self.store.conn.execute(
            "SELECT m.* FROM minutes m JOIN (SELECT serial, max(minute_ms) t FROM minutes GROUP BY serial) x "
            "ON m.serial = x.serial AND m.minute_ms = x.t"
        ):
            self.last_minute[row["serial"]] = dict(row)

    def _refresh_counts(self) -> None:
        self.counts = {
            "notifications": {r[0]: r[1] for r in self.store.conn.execute(
                "SELECT event_type, count(*) FROM notifications GROUP BY event_type")},
            "events": {r[0]: r[1] for r in self.store.conn.execute(
                "SELECT kind, count(*) FROM events GROUP BY kind")},
        }

    async def backup(self) -> None:
        target = self.store.backup(self.cfg.backup_dir, self.cfg.backup_keep)
        self.last_backup = datetime.now(self.cfg.tz).isoformat(timespec="seconds")
        log.info("backup written: %s", target.name)

    async def prune(self) -> None:
        cutoff = now_ms() - self.cfg.raw_retention_days * 86_400_000
        removed = self.store.prune(cutoff)
        self.last_prune = datetime.now(self.cfg.tz).isoformat(timespec="seconds")
        log.info("pruned %d raw samples older than %d days", removed, self.cfg.raw_retention_days)

    def healthy(self) -> tuple[bool, str]:
        """For /health: unhealthy only when the stream was working and then stopped for 30 minutes."""
        if self.cfg.demo:
            return True, "demo"
        newest = max((latest.ts_ms for latest in self.store.latest.values()), default=0)
        if newest == 0:
            return True, "waiting for the first sample"
        age = time.time() - newest / 1000
        if age > 1800:
            return False, f"no sample for {age / 60:.0f} min"
        return True, "ok"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ting-recorder", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("command", nargs="?", choices=["serve", "new-token"], default="serve",
                        help="serve (the default) runs the recorder; new-token writes a random sign-in token to "
                             "TOKEN_FILE (owner-only) without showing it")
    parser.add_argument("--replace", action="store_true", help="new-token: replace a token that is already there")
    args = parser.parse_args(argv)
    try:
        cfg = config.load()
    except config.ConfigError as err:
        print(f"configuration: {err}", file=sys.stderr)
        raise SystemExit(2) from None
    if args.command == "new-token":
        raise SystemExit(_new_token(cfg, args.replace))
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    asyncio.run(_serve(cfg))


def _new_token(cfg: config.Config, replace: bool) -> int:
    """Write a new token to the token file. Never prints it: only where it went and how long it is."""
    if cfg.token:
        print("RECORDER_TOKEN is set, and it wins over the token file: change it there instead.", file=sys.stderr)
        return 1
    token = auth.new_token()
    try:
        auth.write_token(cfg.token_file, token, replace=replace)
    except FileExistsError:
        print(f"{cfg.token_file} already holds a token; --replace makes a new one (and ends every browser session).",
              file=sys.stderr)
        return 1
    except OSError as err:
        print(f"couldn't write {cfg.token_file}: {err.strerror}", file=sys.stderr)
        return 1
    print(f"wrote a new {len(token)}-character token to {cfg.token_file} (owner-only); it is not shown")
    return 0


async def _serve(cfg: config.Config) -> None:
    import uvicorn

    from .web import create_app

    rec = Recorder(cfg)
    await rec.start()
    server = uvicorn.Server(uvicorn.Config(create_app(rec), host="0.0.0.0", port=cfg.port, log_level="warning",
                                           proxy_headers=True, forwarded_allow_ips="*"))
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, lambda: (setattr(server, "should_exit", True), rec.stop.set()))
    log.info("ting-recorder %s on port %d%s", __version__, cfg.port, " (demo)" if cfg.demo else "")
    try:
        await server.serve()
    finally:
        await rec.close()


if __name__ == "__main__":
    main()
