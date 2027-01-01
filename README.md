# ting-recorder

A self-hosted recorder for the [Whisker Labs Ting](https://www.tingfire.com/) electrical-fire sensor. It keeps everything your Ting measures: voltage, Ting's "Hi-Fi" noise index and line frequency four times a second, THD, and Ting's hazard status, outage notifications and outdoor conditions. It shows them in a web UI, serves them to Prometheus, and can publish them to Home Assistant over MQTT.

The Ting app shows the last few seconds and alerts. This keeps the history: what your voltage did overnight, how often it left the normal range, when the power really went out, and whether the sensor's noise level is creeping up.

![The Live page: voltage, frequency, THD and Hi-Fi tiles over 15 minutes of 4-a-second voltage](docs/screenshots/live.png)

> **Unofficial.** Whisker Labs publishes no API, and the Ting has no local one: it talks only to Whisker's cloud, over UDP that looks encrypted. This recorder signs in to that cloud the way the Ting phone app does and reads the same live stream and REST endpoints the app uses, so it can break whenever Whisker changes them. It reads only; it never changes anything on your account. It is not affiliated with Whisker Labs. Check the Ting terms that apply to you before running it.

## What you get

| Page | What it shows |
|---|---|
| **Live** | Voltage, frequency, THD and Hi-Fi as they arrive, the last minute's low and high, the last 15 minutes at 4 readings a second, and Ting's hazard status |
| **History** | 2 hours to a year: every reading for short ranges, then per-minute, per-hour and per-day low, average and high, with sags, swells, cuts and outages marked; CSV export per minute |
| **Events** | Ting's own notifications (outages, restores, sags, swells, hazards) beside what the recorder found itself: sags and swells, and silences it can tell apart as a power cut, a sensor that went quiet, or a gap in its own recording |
| **Power quality** | Share of time inside ANSI C84.1 Range A, a histogram of voltages, sags and swells per day, THD, frequency and Hi-Fi trends |
| **Status** | Sign-in, stream and poll state, what's stored, backups |

Plus a read-only JSON API under `/api/v1` (below), `/metrics` for Prometheus, `/health`, and optional MQTT with Home Assistant discovery.

Colours are chosen for colour-blind readers: hue-distinct series (blue, orange, violet, magenta, yellow), and every status or event also has its own glyph (✓ ▼ ▲ ■ ● ◆) and word.

| | |
|---|---|
| ![History over 7 days](docs/screenshots/history.png) | ![Power quality over 30 days](docs/screenshots/quality.png) |

The screenshots are from the built-in demo data, not a real house.

## Try it with demo data

```bash
mkdir -p data && sudo chown 10001 data
docker compose up
```

Then open <http://localhost:3004>. The demo makes a year of synthetic history and a live 4-a-second signal. No Ting or account needed.

## Run it for your Ting

You need a Ting, the e-mail and password of your Ting app account (an account with two-step verification can't be used: the recorder can't answer the code), and a machine that runs Docker.

1. `mkdir -p data secrets/ting`, then put your e-mail in `secrets/ting/email` and your password in `secrets/ting/password`, one line each. `sudo chown -R 10001 data secrets && chmod 600 secrets/ting/*`.
2. In a `docker-compose.override.yml`, set `TING_DEMO: "0"` and your `TZ` (and anything else from the table below).
3. `docker compose up -d --build`, and watch `docker compose logs -f` for `signed in` and `streaming`.

It streams every sensor on the account unless `TING_SERIALS` names some.

### Sign-in

With no token, anyone who can reach the port can read everything. To require one:

```bash
docker compose exec ting-recorder ting-recorder new-token
```

That writes a random 64-character token to `/data/recorder-token` (`data/recorder-token` beside the compose file, readable by its owner only) and says how long it is, never what it is. Read it once on the host (`sudo cat data/recorder-token`) into your password manager. Each browser then signs in once at `/login` for a 90-day session cookie, and scripts send `Authorization: Bearer <token>`. The token is never put in a URL, where proxies and browser history would keep it.

`/health`, `/metrics` (so Prometheus scrapes without the token), `/static/`, `/manifest.json` and `/login` stay open; every other page and endpoint needs the token or a session, and no other header stands in for them. The file is read on every request: `new-token --replace` takes effect at once and ends every session made with the old token. `RECORDER_TOKEN` in the environment wins over the file.

### How it treats your account

Your Ting login is also your phone app's login, so the recorder is careful with it. One sign-in serves everything. A refused password or an unexpected two-step challenge stops it from trying again for 6 hours, unless you change the credentials files (it notices within a minute). It signs in at most 6 times an hour, renews with a refresh token rather than the password, and never logs the e-mail, password or a token. It never sends the stream's "release" command, which would cut off every other viewer of your Ting's live stream, the app included.

## Settings

All from the environment:

| Variable | Default | Meaning |
|---|---|---|
| `TING_DEMO` | `0` | `1`: synthetic data, no account |
| `TING_SECRETS_DIR` | `/run/secrets/ting` | holds `email` and `password` |
| `TZ` | `UTC` | time zone for pages, CSV, the daily jobs, and where a day starts in daily figures |
| `TING_SERIALS` | all on the account | comma-separated serials to record |
| `TING_NAMES` | the sensor's name in the Ting app | `serial=name,...` to name sensors yourself |
| `NOMINAL_VOLTS` | `120` | 230 in most of Europe; Range A is ±`RANGE_A_PERCENT` (5) of it |
| `SAG_PERCENT`, `SWELL_PERCENT` | `10`, `10` | a sag is below nominal −10 %, a swell above +10 % |
| `GAP_SECONDS` | `60` | a silence at least this long is an event |
| `RAW_RETENTION_DAYS` | `30` | 4-a-second readings (about 17 MB a day per sensor); per-minute summaries are kept for good |
| `STALE_SECONDS` | `60` | reconnect the stream after this long without voltage |
| `BEHIND_SECONDS` | `120` | reconnect the stream when voltage still arrives but the newest reading's own time is this far behind the clock |
| `REST_INTERVAL_SECONDS`, `NOTIFICATIONS_INTERVAL_SECONDS` | `300`, `60` | how often it reads hazard status and the notification history |
| `DB_PATH`, `BACKUP_DIR`, `BACKUP_KEEP` | `/data/ting.db`, `/data/backups`, `7` | a daily backup at 03:20 of everything except the raw readings; raw readings are pruned at 03:50 |
| `RECORDER_TOKEN` or `TOKEN_FILE` | none, `/data/recorder-token` | set a token to require sign-in (a 90-day browser session, or `Authorization: Bearer`); `/health` and `/metrics` stay open. `ting-recorder new-token` writes the file (see *Sign-in*) |
| `MQTT_URL`, `MQTT_USERNAME`, `MQTT_PASSWORD_FILE` | off | publish to MQTT |
| `MQTT_TOPIC_PREFIX`, `MQTT_DISCOVERY_PREFIX` | `ting/`, `homeassistant/` | |
| `PORT`, `LOG_LEVEL` | `3004`, `INFO` | |

## Prometheus

`/metrics` is meant for a one-minute scrape: the newest values (`ting_voltage_volts`, `ting_hifi`, `ting_frequency_hertz`, `ting_thd_ratio{stat}`), the last whole minute (`ting_minute_voltage_volts{stat="min|avg|max"}`, `ting_minute_in_range_ratio`, `ting_minute_samples`), Ting's state (`ting_hazard_state`, `ting_hazard_level{kind}`, `ting_ongoing_outage`, `ting_outdoor_temperature_celsius`, `ting_outage_risk`), counters for notifications and events, and the recorder's own health (`ting_stream_up`, `ting_signin_state`, `ting_stream_ends_total{reason}`, `ting_db_bytes`). Labels are `serial` and `name`. The 4-a-second detail stays in the recorder.

## Home Assistant

With `MQTT_URL` set, each sensor appears as a device with voltage, frequency, THD, Hi-Fi, last-minute low and high, hazard (an enum), outdoor temperature and outage risk, plus binary sensors for an active hazard, a power outage and the live stream. State is published every 10 seconds, retained, with `ting/status` as the availability topic.

## API v1 (stable contract)

Read-only JSON. Fields are added, never renamed or removed; a breaking change would go to `/api/v2`. Times are milliseconds since the epoch.

| Endpoint | Returns |
|---|---|
| `GET /api/v1/sensors` | every sensor: latest reading, last minute, hazard, outage, stream state |
| `GET /api/v1/live?serial=&minutes=15` | `points`: `[ts, voltage, hifi, frequency]`, every reading |
| `GET /api/v1/history?serial=&range=2h\|24h\|7d\|30d\|1y` (or `start`, `end`) | `resolution` (raw, minute, hour, day) and `points`: `[ts, v_min, v_avg, v_max, hifi, frequency, thd]`; a day starts at midnight in `TZ` |
| `GET /api/v1/events?serial=&range=` | Ting's notifications and the recorder's events, newest first |
| `GET /api/v1/quality?serial=&range=` | Range A share, a histogram of minute averages in `bin_volts`-wide bins (by centre), daily figures and event counts by day (from midnight in `TZ`) |
| `GET /api/v1/health` | sign-in, streams, polls, storage, backups |
| `GET /export/minutes.csv?serial=&range=` | per-minute rows in your time zone |
| `GET /export/samples.csv?serial=&start=&end=` | the raw 4-a-second readings, UTC milliseconds, up to 25 hours a request |

## What the numbers mean

- **Voltage** is RMS volts. ANSI C84.1 Range A at the service is ±5 % of nominal (114–126 V at 120 V); utilities aim to stay inside it.
- **Hi-Fi** is Ting's `AveragePeaksMax`, its own measure of high-frequency electrical noise, which is what arcing makes. It has no published unit: compare a sensor with its own usual level.
- **THD** is total harmonic distortion of the voltage, as a share (the pages show %).
- **The sensor's high and low** (`VoltageHi`/`VoltageLo`) are Ting's own long-window extremes, not per-reading. A Ting runs off the outlet it measures, so it goes dark in a power cut and restarts after; a restart resets that high and low onto the present voltage, which is how the recorder tells a power cut from a sensor that only went quiet.

## How it works

```mermaid
flowchart LR
  T[Ting sensor] -- encrypted UDP --> W[Whisker cloud]
  W -- "Cognito sign-in (SRP)" --> R[ting-recorder]
  W -- "SignalR stream, 4 a second" --> R
  W -- "REST: hazards, notifications" --> R
  R --> DB[(SQLite)]
  R --> UI[Web UI and API]
  R --> P[/metrics/]
  R -. optional .-> M[MQTT and Home Assistant]
```

## Development

```bash
uv sync --locked --extra test    # .venv from uv.lock, with the test extra (plain `uv sync` leaves it out)
uv run ruff check . && uv run pytest
python scripts/dev.py 3004          # the demo on http://localhost:3004
python scripts/screenshots.py       # retake the README screenshots (needs Playwright)
```

The tests run offline against stand-ins: a Cognito server doing real SRP-6a (checked against [pycognito](https://github.com/NabuCasa/pycognito)), a SignalR hub, and the REST API.

## Credits

The sign-in flow, the data hub protocol and the REST endpoints were worked out by the community, all MIT-licensed: [simplytoast1/ha-whisker-ting](https://github.com/simplytoast1/ha-whisker-ting) and the projects it builds on, and the protocol notes in [ttammann/Whisker-Ting-Exporter](https://github.com/ttammann/Whisker-Ting-Exporter). This code is written from those notes, not copied.

## Security

Found a problem? Please report it privately: see [SECURITY.md](SECURITY.md).

## License

MIT, see [LICENSE](LICENSE). Not affiliated with Whisker Labs. Check the Ting terms that apply to you before running it.

## Support

This is free and staying that way. If it's useful to you, you can [buy me a coffee](https://buymeacoffee.com/stevenstorie).

Built by [Steven Storie](https://gitlab.com/sstangle73).
