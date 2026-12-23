#!/usr/bin/env python3
"""Etihad fare watcher.

Watches Etihad's own fare calendar on etihad.com/en-gb for a London (LHR) <-> Abu Dhabi
(AUH) return trip, 1 adult in Economy, leaving 24-28 May 2027 and coming back
29 May - 2 Jun 2027 (26 -> 31 May, each date +-2 days). Every price it sees is logged;
when a round trip drops below the threshold it shows a macOS notification and stops.

How it works: it drives a normal Chrome window (separate profile, no automation flags)
through the DevTools port, types the route into the search form, opens the date picker
and steps the "N days trip" control from 1 to 9 days. The page itself requests the
prices; the watcher only reads those responses. It does not log in.

Usage:
  watcher.py           run forever (one check every hour)
  watcher.py --once    run a single check and exit
"""

import argparse
import asyncio
import csv
import datetime as dt
import json
import logging
import os
import shutil
import signal
import logging.handlers
import random
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from dotenv import dotenv_values

from playwright.async_api import async_playwright

# ---------------------------------------------------------------- settings
ORIGIN_QUERY, ORIGIN = "London", "LHR"
DEST_QUERY, DEST = "Abu Dhabi", "AUH"
DEPART_FROM, DEPART_TO = dt.date(2027, 5, 24), dt.date(2027, 5, 28)
RETURN_FROM, RETURN_TO = dt.date(2027, 5, 29), dt.date(2027, 6, 2)
MAX_PRICE_GBP = 500  # alert when a return fare per person is strictly below this

CHECK_EVERY_MIN = (60, 60)  # wait between checks, in minutes
ERROR_RETRY_MIN = 20  # wait after an unexpected error
BLOCKED_BACKOFF_MIN = [90, 180, 360]  # waits after successive bot-check blocks

SITE = "https://www.etihad.com/en-gb/"
CDP_PORT = 9333
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "profile"
LOGS = ROOT / "logs"
PRICES_CSV = LOGS / "prices.csv"
FOUND_FILE = LOGS / "FOUND.json"
CHROME_LOG = LOGS / "chrome.log"
BLOCKED_FILE = LOGS / "blocked-response.txt"

TRIP_LENGTHS = range(
    max(1, (RETURN_FROM - DEPART_TO).days), (RETURN_TO - DEPART_FROM).days + 1
)

log = logging.getLogger("watcher")


class Blocked(Exception):
    """Etihad's bot protection answered with its 'Invalid Request' page."""


class ChromeStartError(RuntimeError):
    """Chrome never opened its DevTools port."""


# ---------------------------------------------------------------- helpers
def setup_logging():
    LOGS.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(LOGS / "watcher.log", maxBytes=1_000_000, backupCount=3)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    log.setLevel(logging.INFO)


def notify(title, message, sound="Glass"):
    if sys.platform != "darwin":
        return
    script = f"display notification {json.dumps(message)} with title {json.dumps(title)} sound name {json.dumps(sound)}"
    subprocess.run(["osascript", "-e", script], check=False)


def push(title, body, priority="urgent"):
    """Phone push via ntfy.sh to the private topic NTFY_TOPIC in .env."""
    topic = os.environ.get("NTFY_TOPIC") or dotenv_values(ROOT / ".env").get("NTFY_TOPIC")
    if not topic:
        log.info("no NTFY_TOPIC in .env; Mac notification only")
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=body.encode(), method="POST",
        headers={"Title": title.replace("⇄", "<->").replace("£", "GBP "),
                 "Priority": priority, "Tags": "airplane",
                 "Click": "https://www.etihad.com/en-gb/"})
    try:
        with urllib.request.urlopen(req, timeout=20):
            log.info("ntfy push sent")
    except Exception as exc:
        log.warning("could not send ntfy push: %s", exc)


def chrome_is_up():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=3):
            return True
    except OSError:
        return False


def ensure_chrome():
    if chrome_is_up():
        return
    log.info("starting Chrome (profile %s)", PROFILE)
    PROFILE.mkdir(exist_ok=True)
    flags = [f"--user-data-dir={PROFILE}", f"--remote-debugging-port={CDP_PORT}",
             "--no-first-run", "--no-default-browser-check", "--window-size=1366,900",
             "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
             "--disable-backgrounding-occluded-windows", "about:blank"]
    if sys.platform == "darwin":
        # `open -n -g` starts a separate Chrome instance without bringing it to the front.
        cmd = ["open", "-n", "-g", "-a", "Google Chrome", "--args", *flags]
    else:
        # Linux (GitHub Actions): a normal, non-headless Chrome on the xvfb display.
        chrome = os.environ.get("CHROME_PATH") or shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        if not chrome:
            raise ChromeStartError("Google Chrome not found")
        cmd = [chrome, "--no-sandbox", *flags]
    # On a Mac a second launch could collide with a slow first one, so only retry on Linux.
    attempts = 1 if sys.platform == "darwin" else 2
    for attempt in range(1, attempts + 1):
        if sys.platform != "darwin":
            # The profile is restored from another runner, whose lock files can stop Chrome starting.
            for lock in PROFILE.glob("Singleton*"):
                lock.unlink(missing_ok=True)
        with CHROME_LOG.open("w" if attempt == 1 else "a") as out:
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(30):
            time.sleep(1)
            if chrome_is_up():
                time.sleep(2)
                return
        log.warning("Chrome did not open its DevTools port (attempt %d of %d, exit code %s)",
                    attempt, attempts, proc.poll())
        if sys.platform != "darwin":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    raise ChromeStartError("Chrome did not open its DevTools port")


async def minimize(ctx, page):
    """Keep the watcher's Chrome window minimized so it stays out of the way."""
    try:
        cdp = await ctx.new_cdp_session(page)
        win = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}})
        await cdp.detach()
    except Exception as exc:
        log.warning("could not minimize Chrome: %s", exc)


async def pause(lo=0.8, hi=2.0):
    await asyncio.sleep(random.uniform(lo, hi))


async def check_not_blocked(page):
    if "Invalid Request" in (await page.title()):
        raise Blocked("site returned 'Invalid Request'")


async def pick_airport(page, field_id, query, code):
    field = page.locator(f"#{field_id}")
    await field.click()
    await pause(0.3, 0.8)
    await page.keyboard.press("ControlOrMeta+A")
    await page.keyboard.press("Backspace")
    await page.keyboard.type(query, delay=random.randint(90, 170))
    option = page.locator(f"a[role=option][id^='{field_id}-item-']").filter(has_text=code).first
    await option.wait_for(state="visible", timeout=15000)
    await pause(0.5, 1.2)
    await option.click()
    await pause()


async def current_trip_length(page):
    text = await page.locator(".calendar-trip-button-prev").locator("xpath=..").inner_text(timeout=15000)
    m = re.search(r"(\d+)\s*days?\s*trip", text)
    if not m:
        raise RuntimeError(f"cannot read trip length from {text!r}")
    return int(m.group(1))


def combos_from(data, nights):
    """Yield (price, depart, return) inside the date window from one fetch-prices response."""
    for month in data.get("pricePerDay", []):
        for ym, days in month.items():
            for entry in days:
                for dd, info in entry.items():
                    try:
                        dep = dt.date(int(ym[:4]), int(ym[4:]), int(dd))
                        price = float(str(info["price"]).replace(",", ""))
                    except (KeyError, ValueError):
                        continue
                    ret = dep + dt.timedelta(days=nights)
                    if DEPART_FROM <= dep <= DEPART_TO and RETURN_FROM <= ret <= RETURN_TO:
                        yield price, dep, ret


# ---------------------------------------------------------------- one check
async def save_screenshot(page, attempt):
    try:
        log.info("page at failure: %s (title %r)", page.url, await asyncio.wait_for(page.title(), 10))
        await page.screenshot(path=LOGS / f"failure-{attempt}.png", timeout=10000)
    except Exception as exc:
        log.warning("could not save a screenshot: %s", exc)


async def save_blocked_response(resp):
    """Keep what Etihad sent with a 403 (no cookies), to show who refused the request."""
    try:
        headers = resp.headers
        body = await asyncio.wait_for(resp.text(), 10)
        lines = [f"{resp.request.method} {resp.url}", f"status: {resp.status}"]
        lines += [f"{h}: {headers[h]}" for h in ("server", "content-type", "retry-after") if h in headers]
        BLOCKED_FILE.write_text("\n".join(lines) + "\n\n" + body[:20000])
        log.info("403 response: server %s, body %r", headers.get("server", "?"), body[:500])
    except Exception as exc:
        log.warning("could not save the 403 response: %s", exc)


async def run_check():
    """Return (rows, problem).

    rows: dicts with price, currency, depart, return, nights, cheapest first.
    problem: the exception that cut the check short, or None. Prices read before it are
    still in rows. A failed attempt is retried once, but never after a bot-check block.
    """
    for old in LOGS.glob("failure-*.png"):
        old.unlink()
    BLOCKED_FILE.unlink(missing_ok=True)
    captured, problem = {}, None
    for attempt in (1, 2):
        try:
            await read_calendar(captured, attempt)
            problem = None
            break
        except (Blocked, ChromeStartError) as exc:
            problem = exc
            break
        except Exception as exc:
            problem = exc
            if attempt == 1:
                log.warning("attempt 1 failed, reloading and trying once more: %s", exc)
                await pause(5, 10)

    missing = [n for n in TRIP_LENGTHS if n not in captured]
    if missing:
        log.warning("no calendar prices for trip lengths %s", missing)
    if not captured and problem is None:
        problem = RuntimeError("no calendar prices captured")

    found = []
    for nights, data in captured.items():
        if nights not in TRIP_LENGTHS:
            continue
        for price, dep, ret in combos_from(data, nights):
            found.append({"price": price, "currency": data.get("currency", "?"),
                          "depart": dep.isoformat(), "return": ret.isoformat(), "nights": nights})
    return sorted(found, key=lambda r: r["price"]), problem


async def read_calendar(captured, attempt):
    """Go through the search form once, adding {trip length: response} to captured."""
    ensure_chrome()
    statuses = []

    async def on_response(resp):
        if "fetch-prices" not in resp.url or resp.request.method != "POST":
            return
        statuses.append(resp.status)
        if resp.status == 403:
            await save_blocked_response(resp)
            return
        try:
            req = json.loads(resp.request.post_data or "{}")
            if (req.get("originAirportCode"), req.get("destinationAirportCode"),
                    req.get("cabinClass"), req.get("tripType")) != (ORIGIN, DEST, "ECONOMY", "RT"):
                log.warning("ignoring calendar response for a different search: %s", req)
                return
            if resp.status == 200:
                captured[int(req["tripDuration"])] = await resp.json()
        except Exception as exc:  # a bad response must not kill the check
            log.warning("could not read calendar response: %s", exc)

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        ctx = browser.contexts[0]
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        for extra in ctx.pages[1:]:  # keep a single tab
            await extra.close()
        await minimize(ctx, page)
        page.on("response", on_response)
        try:
            resp = await page.goto(SITE, wait_until="domcontentloaded", timeout=60000)
            if resp and resp.status == 403:
                await save_blocked_response(resp)
                raise Blocked("homepage returned 403")
            await pause(4, 7)
            await check_not_blocked(page)
            try:
                await page.click("#onetrust-accept-btn-handler", timeout=3000)
                await pause()
            except Exception:
                pass

            await page.get_by_text("Round trip", exact=True).first.click()
            await pause(0.5, 1.0)
            await pick_airport(page, "fsporigin", ORIGIN_QUERY, ORIGIN)
            await pick_airport(page, "fspdestination", DEST_QUERY, DEST)

            # The guests panel opens after the destination; the default is 1 adult, Economy.
            if not await page.get_by_text("1 Guest, Economy", exact=False).first.is_visible():
                raise RuntimeError("guests/cabin is not '1 Guest, Economy'")
            await page.get_by_role("button", name="Continue").first.click()
            await page.locator(".calendar-trip-button-prev").wait_for(state="visible", timeout=20000)
            await pause(2, 4)

            async def wait_for(n):
                for _ in range(40):
                    if n in captured or (statuses and statuses[-1] == 403):
                        break
                    await asyncio.sleep(0.5)
                if statuses and statuses[-1] == 403:
                    raise Blocked("calendar prices returned 403")

            # Step the trip length up to the longest, then down to the shortest.
            n = await current_trip_length(page)
            await wait_for(n)
            for direction, target in (("next", max(TRIP_LENGTHS)), ("prev", min(TRIP_LENGTHS))):
                while (n < target) if direction == "next" else (n > target):
                    await page.click(f".calendar-trip-button-{direction}")
                    await pause(1.0, 2.0)
                    new_n = await current_trip_length(page)
                    if new_n == n:
                        log.info("trip length stops at %d days", n)
                        break
                    n = new_n
                    await wait_for(n)
                    await pause(1.5, 3.5)
        except Blocked:
            await save_screenshot(page, attempt)
            raise
        except Exception:
            await save_screenshot(page, attempt)
            if 403 in statuses:
                raise Blocked("calendar prices returned 403")
            try:
                title = await asyncio.wait_for(page.title(), 10)
            except Exception:
                title = ""
            if "Invalid Request" in title:
                raise Blocked("site returned 'Invalid Request'")
            raise
        finally:
            page.remove_listener("response", on_response)


def record(rows):
    new = not PRICES_CSV.exists()
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    with PRICES_CSV.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["checked_at", "depart", "return", "nights", "price", "currency"])
        for r in rows:
            w.writerow([stamp, r["depart"], r["return"], r["nights"], f'{r["price"]:.0f}', r["currency"]])


def describe(r):
    dep = dt.date.fromisoformat(r["depart"])
    ret = dt.date.fromisoformat(r["return"])
    sym = "£" if r["currency"] == "GBP" else r["currency"] + " "
    return f"{sym}{r['price']:.0f}: out {dep:%a %d %b}, back {ret:%a %d %b} ({r['nights']} nights)"


# ---------------------------------------------------------------- main loop
async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one check and exit")
    args = ap.parse_args()
    setup_logging()

    if FOUND_FILE.exists() and not args.once:
        log.info("a fare under £%d was already found (%s); delete it to watch again", MAX_PRICE_GBP, FOUND_FILE)
        return 0

    log.info("watching %s<->%s, out %s..%s, back %s..%s, alert below £%d",
             ORIGIN, DEST, DEPART_FROM, DEPART_TO, RETURN_FROM, RETURN_TO, MAX_PRICE_GBP)
    state_file = LOGS / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    blocked_streak, error_streak = state.get("blocked", 0), state.get("errors", 0)
    while True:
        status = 0
        try:
            rows, problem = await run_check()
            record(rows)
            if rows:
                log.info("checked %d date pairs; cheapest %s", len(rows), describe(rows[0]))
            elif problem is None:
                log.warning("calendar had no prices for the date window")
            hits = [r for r in rows if r["currency"] == "GBP" and r["price"] < MAX_PRICE_GBP]
            if rows and rows[0]["currency"] != "GBP":
                log.warning("prices came back in %s, not GBP; not comparing", rows[0]["currency"])
            if hits:
                state_file.write_text(json.dumps({"blocked": 0, "errors": 0}))
                best = hits[0]
                FOUND_FILE.write_text(json.dumps({"found_at": dt.datetime.now().isoformat(timespec="seconds"),
                                                  "fares": hits}, indent=2))
                log.info("FOUND %d fare(s) under £%d; best %s", len(hits), MAX_PRICE_GBP, describe(best))
                title = "Etihad LHR⇄AUH under £%d" % MAX_PRICE_GBP
                notify(title, describe(best) + ". Calendar price; search those dates on etihad.com to book.")
                push(title,
                           "Return fares under £%d per person (Economy, 1 adult), from Etihad's fare calendar:\n\n" % MAX_PRICE_GBP
                           + "\n".join("  " + describe(r) for r in hits)
                           + "\n\nSearch those dates on https://www.etihad.com/en-gb/ to confirm and book."
                           + "\nThe watcher has stopped checking.")
                return 0
            if problem:  # any prices read are recorded, but the check still counts as failed
                raise problem
            blocked_streak = error_streak = 0
            wait = random.uniform(*CHECK_EVERY_MIN)
        except Blocked as exc:
            wait = BLOCKED_BACKOFF_MIN[min(blocked_streak, len(BLOCKED_BACKOFF_MIN) - 1)]
            blocked_streak += 1
            status = 2
            log.warning("blocked by Etihad's bot check (%s); waiting %d min", exc, wait)
            if blocked_streak == 4:
                notify("Etihad fare watcher", "Etihad has blocked the last 4 checks; still retrying.", "Basso")
                push("Etihad fare watcher", "Etihad has blocked the last 4 checks; still retrying.", "default")
        except Exception as exc:
            error_streak += 1
            wait = ERROR_RETRY_MIN
            status = 1
            log.exception("check failed: %s", exc)
            if error_streak == 5:
                notify("Etihad fare watcher", f"5 checks in a row failed: {exc}", "Basso")
                push("Etihad fare watcher", f"5 checks in a row failed: {exc}", "default")
        if args.once:
            # remember streaks between single runs (scheduled CI runs)
            state_file.write_text(json.dumps({"blocked": blocked_streak, "errors": error_streak}))
            return status
        log.info("next check in %.0f min", wait)
        await asyncio.sleep(wait * 60)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
