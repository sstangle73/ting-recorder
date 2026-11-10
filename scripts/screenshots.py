#!/usr/bin/env python3
"""Retake the README's screenshots from the demo data.

Start the demo first (`docker compose up`, or `python scripts/dev.py 3004`), then:

    pip install playwright && playwright install chromium
    python scripts/screenshots.py --url http://localhost:3004

Writes docs/screenshots/{live,history,events,quality}.png (or --out), in the dark theme.
"""

from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = [("live", "/"), ("history", "/history?range=7d"), ("events", "/events?range=1y"),
         ("quality", "/quality?range=30d")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="http://localhost:3004")
    ap.add_argument("--out", default=str(ROOT / "docs" / "screenshots"))
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=860)
    ap.add_argument("--channel", default=None, help="a browser channel, e.g. chrome, instead of Playwright's own")
    args = ap.parse_args()
    from playwright.sync_api import sync_playwright

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=args.channel) if args.channel else p.chromium.launch()
        page = browser.new_page(viewport={"width": args.width, "height": args.height}, color_scheme="dark")
        for name, path in PAGES:
            page.goto(args.url.rstrip("/") + path, wait_until="networkidle")
            page.wait_for_timeout(2500)
            page.screenshot(path=str(out / f"{name}.png"))
            print("wrote", out / f"{name}.png")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
