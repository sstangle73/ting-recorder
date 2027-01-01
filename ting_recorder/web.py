"""The web UI, the read-only JSON API (/api/v1, a contract: add, never rename or remove), the CSV export, /metrics
and /health."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__, auth, metrics, queries, rest
from .store import connect, now_ms

HERE = Path(__file__).parent
DAY_MS = 86_400_000
RANGES = {"2h": 2 * 3_600_000, "24h": DAY_MS, "7d": 7 * DAY_MS, "30d": 30 * DAY_MS, "1y": 365 * DAY_MS}


def create_app(rec: Any) -> FastAPI:
    app = FastAPI(title="ting-recorder", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    # The pages ask for /static/app.js?v=<hash of the files>, so a browser holding an older copy fetches the new one
    # after an update instead of running new pages against old scripts.
    asset_v = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((HERE / "static").iterdir())
                                      if f.is_file())).hexdigest()[:12]

    def token() -> str:
        return auth.resolve_token(rec.cfg.token, rec.cfg.token_file)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        if not auth.allowed(token(), request.url.path, request.headers.get("authorization"),
                            request.cookies.get(auth.COOKIE)):
            if request.url.path.startswith(("/api/", "/export/")):
                return JSONResponse({"error": "sign in required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    async def read(fn: Any, *args: Any) -> Any:
        def run() -> Any:
            conn = connect(rec.store.path, readonly=True)
            try:
                return fn(conn, *args)
            finally:
                conn.close()
        return await asyncio.to_thread(run)

    def serial_or_404(serial: str | None) -> str:
        known = list(rec.serials) or list(rec.store.latest)
        if serial is None:
            if not known:
                raise HTTPException(404, "no sensor yet")
            return known[0]
        if serial not in known:
            raise HTTPException(404, "unknown sensor")
        return serial

    def page(request: Request, name: str, title: str, **extra: Any) -> HTMLResponse:
        lo, hi = rec.cfg.range_a
        ctx = {
            "title": title, "page": name, "version": __version__, "asset_v": asset_v, "demo": rec.cfg.demo,
            "tz": str(rec.cfg.tz.key), "sensors": [{"serial": s, "name": rec.name_for(s)} for s in rec.serials],
            "range_a": [lo, hi], "nominal": rec.cfg.nominal_volts, "sag_below": rec.cfg.sag_below,
            "swell_above": rec.cfg.swell_above, "signed_in": bool(token()), **extra,
        }
        return templates.TemplateResponse(request, f"{name}.html", ctx)

    # ---- pages -----------------------------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def live_page(request: Request) -> HTMLResponse:
        return page(request, "live", "Live")

    @app.get("/history", response_class=HTMLResponse)
    async def history_page(request: Request) -> HTMLResponse:
        return page(request, "history", "History")

    @app.get("/events", response_class=HTMLResponse)
    async def events_page(request: Request) -> HTMLResponse:
        return page(request, "events", "Events")

    @app.get("/quality", response_class=HTMLResponse)
    async def quality_page(request: Request) -> HTMLResponse:
        return page(request, "quality", "Power quality")

    @app.get("/status", response_class=HTMLResponse)
    async def health_page(request: Request) -> HTMLResponse:
        return page(request, "health", "Status")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> HTMLResponse:
        return page(request, "login", "Sign in", error=None)

    @app.post("/login")
    async def login(request: Request) -> Response:
        tok = token()
        if not tok:
            return RedirectResponse("/", status_code=303)
        form = parse_qs((await request.body())[:4096].decode("utf-8", "replace"))  # no multipart dependency
        token_value = (form.get("token") or [""])[0]
        if not auth.same(token_value.strip(), tok):
            await asyncio.sleep(1)
            return page(request, "login", "Sign in", error="That token isn't right.")
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(auth.COOKIE, auth.make_session(tok), max_age=auth.SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")
        return resp

    @app.post("/logout")
    async def logout() -> Response:
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE)
        return resp

    # ---- API v1 ----------------------------------------------------------------------------------------------

    @app.get("/api/v1/sensors")
    async def sensors() -> list[dict[str, Any]]:
        out = []
        for serial in rec.serials:
            latest = rec.store.latest.get(serial)
            st = rec.device_states.get(serial)
            session = rec.sessions.get(serial)
            out.append({
                "serial": serial,
                "name": rec.name_for(serial),
                "firmware": st.firmware if st else None,
                "hazard": st.hazard if st else "unknown",
                "hazard_words": rest.HAZARD_WORDS[st.hazard if st else "unknown"],
                "efh_level": st.efh_level if st else None,
                "ufh_level": st.ufh_level if st else None,
                "fire": st.fire if st else None,
                "frozen_pipe": st.frozen_pipe if st else None,
                "outdoor_c": st.outdoor_c if st else None,
                "outage_risk": st.outage_risk if st else None,
                "ongoing_outage": bool(rec.ongoing_outage.get(serial)),
                "streaming": bool(rec.cfg.demo or (session and session.status.connected)),
                "latest": None if not latest or not latest.ts_ms else {
                    "ts_ms": latest.ts_ms, "voltage": latest.voltage, "hifi": latest.hifi,
                    "frequency": latest.frequency, "thd": list(latest.thd), "rolling": list(latest.hilo)},
                "last_minute": rec.last_minute.get(serial),
                "rest_polled_ms": rec.last_poll_ms or None,
            })
        return out

    @app.get("/api/v1/live")
    async def live(serial: str | None = None, minutes: int = 15) -> dict[str, Any]:
        s = serial_or_404(serial)
        minutes = max(1, min(minutes, 120))
        rec.store.flush()
        return {"serial": s, "points": await read(queries.live, s, now_ms() - minutes * 60_000)}

    def window(range_: str | None, start: int | None, end: int | None) -> tuple[int, int]:
        end = end or now_ms()
        if start is None:
            start = end - RANGES.get(range_ or "24h", DAY_MS)
        if start >= end or end - start > 10 * 365 * DAY_MS:
            raise HTTPException(400, "bad time range")
        return start, end

    @app.get("/api/v1/history")
    async def history(serial: str | None = None, range: str | None = None,  # noqa: A002 - the query name
                      start: int | None = None, end: int | None = None) -> dict[str, Any]:
        s = serial_or_404(serial)
        a, b = window(range, start, end)
        if b - a <= queries.RAW_MAX_MS:
            rec.store.flush()
        return {"serial": s, "start": a, "end": b, **await read(queries.history, s, a, b, rec.cfg.tz)}

    @app.get("/api/v1/events")
    async def events(serial: str | None = None, range: str | None = "30d",  # noqa: A002
                     start: int | None = None, end: int | None = None) -> dict[str, Any]:
        a, b = window(range, start, end)
        return {"start": a, "end": b, "events": await read(queries.events, a, b, serial)}

    @app.get("/api/v1/quality")
    async def quality(serial: str | None = None, range: str | None = "30d",  # noqa: A002
                      start: int | None = None, end: int | None = None) -> dict[str, Any]:
        s = serial_or_404(serial)
        a, b = window(range, start, end)
        data = await read(queries.quality, s, a, b, rec.cfg.nominal_volts, rec.cfg.tz)
        lo, hi = rec.cfg.range_a
        return {"serial": s, "start": a, "end": b, "range_a": [lo, hi], **data}

    @app.get("/api/v1/health")
    async def health_api() -> dict[str, Any]:
        ok, why = rec.healthy()
        ids = rec.identities
        return {
            "ok": ok, "status": why, "version": __version__, "demo": rec.cfg.demo,
            "started_ms": rec.started_ms,
            "signin": {"state": ids.state if ids else ("demo" if rec.cfg.demo else "none"),
                       "last_error": ids.last_error if ids else None, "counts": dict(ids.signins) if ids else {}},
            "streams": [{"serial": s, "connected": x.status.connected, "subscribed": x.status.subscribed,
                         "connects": x.status.connects, "ends": x.status.ends, "discarded": x.status.discarded,
                         "last_error": x.status.last_error} for s, x in rec.sessions.items()],
            "rest": {"polled_ms": rec.last_poll_ms or None, "notifications_ms": rec.last_notifications_ms or None,
                     "errors": rec.rest_errors},
            "mqtt": None if rec.mqtt is None else {"connected": rec.mqtt.connected, "published": rec.mqtt.published},
            "db": {"bytes": _size(rec.store.path), "samples_written": rec.store.written,
                   **await read(queries.counts)},
            "backup": {"last": rec.last_backup, "files": sorted(p.name for p in rec.cfg.backup_dir.glob("ting-*.db"))
                       if rec.cfg.backup_dir.exists() else []},
            "prune": {"last": rec.last_prune, "raw_retention_days": rec.cfg.raw_retention_days},
            "sessions": await read(queries.sessions),
        }

    # ---- export, metrics, health -----------------------------------------------------------------------------

    @app.get("/export/minutes.csv")
    async def minutes_csv(serial: str | None = None, range: str | None = "30d",  # noqa: A002
                          start: int | None = None, end: int | None = None) -> Response:
        s = serial_or_404(serial)
        a, b = window(range, start, end)
        rows = await read(queries.minutes_csv_rows, s, a, b)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "voltage_min", "voltage_avg", "voltage_max", "samples", "in_range_a", "hifi_min",
                    "hifi_avg", "hifi_max", "frequency_min", "frequency_avg", "frequency_max", "thd_ratio"])
        for r in rows:
            w.writerow([datetime.fromtimestamp(r[0] / 1000, rec.cfg.tz).isoformat(), *list(r)[1:]])
        name = f"ting-{s}-minutes.csv"
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/export/samples.csv")
    async def samples_csv(start: int, end: int, serial: str | None = None) -> Response:
        """The raw readings, for copying them somewhere that keeps them longer. Times stay UTC milliseconds."""
        s = serial_or_404(serial)
        if not 0 < end - start <= queries.SAMPLES_MAX_MS:
            raise HTTPException(400, "start and end must be at most 25 hours apart")
        rec.store.flush()

        def body() -> str:
            conn = connect(rec.store.path, readonly=True)
            try:
                buf = io.StringIO()
                w = csv.writer(buf, lineterminator="\n")
                w.writerow(["ts_ms", "voltage", "hifi", "frequency"])
                w.writerows(tuple(r) for r in queries.samples_csv_rows(conn, s, start, end))
                return buf.getvalue()
            finally:
                conn.close()
        return Response(await asyncio.to_thread(body), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="ting-{s}-samples.csv"'})

    @app.get("/metrics")
    async def prom() -> PlainTextResponse:
        return PlainTextResponse(metrics.render(rec), media_type="text/plain; version=0.0.4")

    @app.get("/health")
    async def health() -> JSONResponse:
        ok, why = rec.healthy()
        return JSONResponse({"ok": ok, "status": why}, status_code=200 if ok else 503)

    @app.get("/manifest.json")
    async def manifest() -> JSONResponse:
        return JSONResponse({"name": "Ting recorder", "short_name": "Ting", "start_url": "/", "display": "standalone",
                             "background_color": "#101418", "theme_color": "#2563eb",
                             "icons": [{"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})

    app.state.started = time.time()
    return app


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
