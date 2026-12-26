"""
Outdoor-light lamp trigger for Alexa — no hardware needed.

Every run (started every 5 minutes by cron-job.org):
  1. Pulls modeled solar radiation (W/m²) for your location from Open-Meteo
     (free, no API key, 15-minute resolution for the US).
  2. When the light has dropped below your "dark" threshold, calls a Voice
     Monkey URL once, which triggers an Alexa routine that turns your lamps on.

If a run fails at dusk, the next run that gets a live reading catches up.
state.json (kept in the GitHub Actions cache) remembers when the lamps were
last triggered, so each dusk triggers them only once.

Rough conversion: 1 W/m² of sunlight ≈ 120 lux.
  32 W/m²  ≈  3,800 lux outdoors  -> indoors is getting dim

Settings come from environment variables (GitHub Secrets):
  LIGHTS_ON_URL   - Voice Monkey trigger URL for the "lamps on" routine
  LIGHTS_OFF_URL  - optional, for a "lamps off" routine in the morning
"""

import os
import sys
import json
import time
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# ---------- TUNE THESE ----------
LATITUDE = 40.7831      # Manhattan — change to your exact spot
LONGITUDE = -73.9712
DARK_WM2 = 29.0         # lamps ON when radiation drops below this
BRIGHT_WM2 = 60.0       # lamps OFF when radiation rises above this
TZ = "America/New_York"
CATCH_UP_MINUTES = 75   # keep trying this long after the light drops
SAME_DUSK_MINUTES = 45  # the model can shift a drop by 15-30 min; treat as one
NOT_BEFORE = datetime(2026, 12, 27)  # new logic starts Dec 27, 2026
STATE_FILE = "state.json"
# --------------------------------

# Some services (Voice Monkey among them) reject Python's default
# "Python-urllib" user agent with 403 Forbidden, so we send a normal one.
HEADERS = {"User-Agent": "Mozilla/5.0 (lamp-light-trigger; +github.com/ankhesh)"}

API = (
    "https://api.open-meteo.com/v1/forecast"
    f"?latitude={LATITUDE}&longitude={LONGITUDE}"
    "&minutely_15=shortwave_radiation"
    "&past_minutely_15=8&forecast_minutely_15=1"
    f"&timezone={TZ.replace('/', '%2F')}"
)


def fetch(url: str, attempts: int = 3) -> bytes | None:
    """GET a URL with retries. Returns the body, or None if every attempt failed."""
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except Exception as e:
            print(f"  attempt {i + 1} failed: {e!r}")
            if i < attempts - 1:
                time.sleep(5)
    return None


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def trigger(url_env: str, label: str) -> bool:
    """Call Voice Monkey. Returns True only if it accepted the request."""
    url = (os.environ.get(url_env) or "").strip()   # strip stray spaces/newlines
    if not url:
        print(f"{label}: no {url_env} set, skipping")
        return False
    print(f"{label}: calling Voice Monkey...")
    if fetch(url) is None:
        return False
    print(f"{label}: triggered")
    return True


def last_crossing(readings: list, went: str) -> datetime | None:
    """Time of the most recent reading that crossed the dark/bright threshold."""
    for (_, prev), (t, cur) in reversed(list(zip(readings, readings[1:]))):
        if went == "dark" and cur < DARK_WM2 <= prev:
            return t
        if went == "bright" and prev <= BRIGHT_WM2 < cur:
            return t
    return None


def handle(state: dict, readings: list, now: datetime,
           went: str, url_env: str, label: str) -> bool:
    """Trigger once for a recent crossing. Returns False if it should be retried."""
    crossed = last_crossing(readings, went)
    if crossed is None:
        return True
    age = now - crossed
    if age > timedelta(minutes=CATCH_UP_MINUTES):
        return True
    done = state.get(f"last_{went}")
    if done and datetime.fromisoformat(done) >= crossed - timedelta(minutes=SAME_DUSK_MINUTES):
        print(f"{label}: already done at {done[11:16]}")
        return True
    if not (os.environ.get(url_env) or "").strip():
        return True
    if trigger(url_env, label):
        state[f"last_{went}"] = now.isoformat(timespec="seconds")
        return True
    # Retry quietly; only fail (and send an email) when time is running out
    if age > timedelta(minutes=CATCH_UP_MINUTES - 10):
        return False
    print(f"::warning::{label}: Voice Monkey call failed, will retry in 5 min")
    return True


def main() -> None:
    now = datetime.now(ZoneInfo(TZ)).replace(tzinfo=None)
    state = load_state()

    body = fetch(API)
    data = {}
    if body is not None:
        try:
            data = json.loads(body.decode()).get("minutely_15") or {}
        except ValueError:
            print("Weather reply was not valid JSON")

    # Keep only intervals that have already happened
    readings = [
        (datetime.fromisoformat(t), v)
        for t, v in zip(data.get("time", []), data.get("shortwave_radiation", []))
        if v is not None and datetime.fromisoformat(t) <= now
    ]
    if len(readings) < 2 or now - readings[-1][0] > timedelta(minutes=30):
        print("No live reading this run, will retry in 5 min")
        save_state(state)
        return

    current_time, current = readings[-1]
    print(f"{current_time:%H:%M}  radiation={current:.0f} W/m² "
          f"(~{current * 120:,.0f} lux)  previous={readings[-2][1]:.0f}")

    ok = True
    if now < NOT_BEFORE:
        print(f"Lamps paused until {NOT_BEFORE:%b %d}")
    elif current < DARK_WM2:
        ok = handle(state, readings, now, "dark", "LIGHTS_ON_URL", "Lamps ON")
    elif current > BRIGHT_WM2:
        ok = handle(state, readings, now, "bright", "LIGHTS_OFF_URL", "Lamps OFF")
    save_state(state)
    if not ok:
        sys.exit("Voice Monkey kept failing, so this change was missed")


if __name__ == "__main__":
    main()
