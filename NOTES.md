# Etihad fare watcher: how it was built

A record of how this watcher came about, what was tried, and how it works now.

## Goal

Get a push notification when an Etihad return fare is **under £500 per person**:

| | |
|---|---|
| Route | London Heathrow (LHR) ⇄ Abu Dhabi (AUH) |
| Dates | 26 May → 31 May 2027, each ±2 days: **out 24–28 May, back 29 May–2 Jun** |
| Travellers | 1 adult, Economy (any fare, including the cheapest basic fare) |
| Pairs checked | 25 (5 outbound days × 5 return days, trips of 1 to 9 nights) |

## What happened, in order

1. **Logging in (dropped).** The first plan was to log in to an Etihad Guest account.
   The password was accepted, but Etihad then asks for a 6-digit code sent by email
   on every new login. That can't run unattended, and fares are the same without
   logging in, so the watcher **does not log in**.

2. **Bot protection.** etihad.com is protected by Akamai. Visiting it with
   Playwright-launched Chrome got blocked (HTTP 403 "Invalid Request") after about
   6 visits. Options considered: a flight-price API, slow polite scraping, or hiding
   the automation markers. **Chosen:** run a normal Chrome (its own profile, started
   normally, not by Playwright) and attach to it over the DevTools port. There,
   `navigator.webdriver` is `false` and cookies persist like a regular visitor's.

3. **Found the fare calendar.** In the search form's date picker Etihad shows a price
   under each day ("Prices in GBP for N days trip, per guest"). It is filled by:

   ```
   POST https://www.etihad.com/ada-services/bff-calendar-pricing/service/instant-search/v2/fetch-prices
   {"originAirportCode":"LHR","originAirportCityCode":"LON","originAirportCountryCode":"GB",
    "destinationAirportCode":"AUH","cabinClass":"ECONOMY","passengerTypeCode":"ADT",
    "tripType":"RT","departureDate":null,"tripDuration":"5"}
   ```

   One response holds the lowest round-trip price per departure day (Dec 2026 to
   mid-June 2027) for a trip of `tripDuration` days. So 9 responses (1–9 days) cover
   all 25 date pairs.

4. **Calling the endpoint directly got blocked** within a couple of calls. Clicking
   through the calendar like a person does not. So the watcher **drives the real
   form** (types the airports, opens the date picker, steps the "N days trip" arrows
   from 1 to 9) and only *reads* the responses the page itself requests.

5. **First live check (20 Dec 2026, 00:16 local):** all 25 pairs read, cheapest
   **£580** (e.g. out Mon 24 May, back Mon 31 May). Nothing under £500 yet.

6. **Notifications.** A Mac notification first. Email via Gmail was offered and
   declined, so alerts go to **ntfy.sh** instead: a push to a private, random topic
   that's subscribed in the ntfy phone app. The topic is stored as the GitHub secret
   `NTFY_TOPIC`, not in the code.

7. **Where it runs.** A macOS background job was built first. AWS was considered next:
   EC2 costs about £12–15 a month, and Lambda is nearly free but headless-only, with
   AWS addresses that Akamai distrusts. **Chosen:** GitHub Actions, every 2 hours,
   free.

8. **First GitHub run (20 Dec 2026, 11:02 UTC): success.** GitHub's servers got past
   the bot check and no fare was under £500. The schedule is active.

## How it works now

`.github/workflows/fare-watch.yml`, at 17 minutes past every 2nd hour (UTC), plus a
manual **Run workflow** button:

1. Installs Python, the requirements and `xvfb` (a virtual screen).
2. Restores the Chrome profile and logs from the Actions cache, so Etihad sees a
   returning visitor.
3. Runs `xvfb-run python watcher.py --once`: real Google Chrome, **not headless**, on
   the virtual screen.
4. Writes the 10 cheapest fares to the run's summary page and uploads `logs/` as an
   artifact (kept 7 days).
5. If a fare is under £500: sends an **urgent ntfy push** listing every matching fare,
   then **disables the workflow** (`gh workflow disable`) so it stops checking.

`watcher.py --once` exit codes: `0` checked fine, `1` error, `2` blocked by Etihad.
A failed or blocked check therefore shows as a red run. Blocked and failed counts
carry between runs in `logs/state.json`. After **4 blocks** or **5 failures in a
row** it sends one normal-priority push, so it never fails silently.

If the calendar fails partway, the watcher reloads and tries once more (never after a
block). Prices already read are still logged and can trigger an alert, but the run stays
red. `logs/failure-*.png` and `logs/chrome.log` in the run's artifact show what happened;
`logs/blocked-response.txt` holds what Etihad sent with a 403.
Logs are cached after every run; the Chrome profile only after a good one.

## Files

| File | What it is |
|---|---|
| `watcher.py` | The watcher. Settings (route, dates, £500 limit) are at the top. |
| `requirements.txt` | `playwright`, `python-dotenv` (Playwright only drives the installed Chrome; no browser download) |
| `.github/workflows/fare-watch.yml` | The 2-hourly GitHub Actions job |

Kept only on the Mac, not in this repo: the macOS LaunchAgent and the
`start.sh` / `stop.sh` / `status.sh` scripts (for running it hourly on a Mac instead),
`.env` (ntfy topic) and the Chrome profile.

## Good to know

- **Calendar prices can be slightly stale.** After an alert, search those dates on
  etihad.com/en-gb to confirm before booking.
- **To watch again after an alert:** re-enable the workflow in the Actions tab.
- **To change dates, route or limit:** edit the settings at the top of `watcher.py`.
- **GitHub pauses scheduled workflows after 60 days without commits** in public
  repos. GitHub emails a warning; click "Enable workflow" to resume.
- **If Etihad starts blocking GitHub's servers,** the Mac setup is the fallback. It
  worked from a home connection.
- Automating etihad.com is likely against Etihad's terms. It is kept to one
  calendar read every 2 hours, without logging in.
