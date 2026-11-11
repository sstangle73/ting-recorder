# ting-recorder: notes for coding agents

Read [README.md](README.md) first: what it is, the settings, the API v1 contract.

## Layout

- `ting_recorder/`: `cognito.py` (SRP sign-in), `identity.py` (when to sign in: holds, back-off, rate limit), `signalr.py` and `hub.py` (the live stream), `decode.py` (frames to readings), `rest.py` (hazards, notifications), `store.py` (SQLite, rollups, backups, prune), `infer.py` (sags, swells, cuts, silences), `metrics.py`, `mqtt.py`, `auth.py`, `queries.py` (read-only SQL), `web.py` (pages, API, CSV), `main.py` (the `Recorder` that runs it all in one asyncio loop), `demo.py` (synthetic data).
- `templates/` and `static/`: Jinja2 pages, plain JS with ECharts (pinned on jsDelivr with an integrity hash), no build step.
- `tests/`: pytest, offline. `fakes.py` has a real SRP-6a Cognito server, a SignalR hub and REST stand-ins.
- `scripts/dev.py` (the demo), `scripts/screenshots.py` (the README pictures).

## Rules

- **Never send `UnInitializeStreaming`.** One client's release ends the stream for every client of that sensor, the Ting app included. A test checks the hub never sees one.
- **Be gentle with the account.** It is the owner's phone-app login: keep the hold after a refused password, the hourly limit and refresh-first renewal (`identity.py`). Never log the e-mail, password, tokens, the API key or the user id in a URL.
- **No host, address, serial or name of any one deployment** in code, defaults, comments, tests or commit messages. Deployment notes go in a git-ignored `CLAUDE.local.md`.
- **API v1 is a contract**: add, never rename or remove.
- **The sign-in token** (`auth.py`): only a bearer or a signed session cookie proves it. Never let a header the client sets (`Sec-Fetch-Site`, `Origin`, `Referer`, `X-Forwarded-*`) or the client's address stand in for it: sensorpush-recorder's GHSA-j7mj-3739-5mg9 was exactly that. A new route is guarded by default; only `auth.PUBLIC_PREFIXES` is open, and `test_every_other_route_needs_the_token` checks every GET route. Never print or log the token, and never take it in a URL.
- **Colour-blind safe.** Hue-distinct colours (blue, orange, violet, magenta, yellow), never red against green as the only signal, and every series, status or event also carries a glyph or a word. Check a new chart in grayscale.
- **Times:** stored as UTC milliseconds at the sensor's own time (`DataTimeUtc`), never arrival time; shown in `TZ`.
- **Tests:** `ruff check .` and `pytest` (see `.gitlab-ci.yml`). Add a test for every new page, endpoint or field.
