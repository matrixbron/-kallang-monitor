"""
ActiveSG court-release monitor - Kallang Tennis Centre (14 outdoor courts).

Reads ActiveSG's public availability feed (no login needed) and sends a
Telegram message when a court becomes bookable that wasn't before.

Rules
  * Only instant-booking dates are watched. Dates still in the ballot stage
    are ignored.
  * ActiveSG opens a new date for instant booking at 12pm each day (12 days
    ahead). A date appearing for the first time is recorded silently; only
    changes after that trigger an alert.
  * A date missing from ActiveSG's response means every court is booked.
  * If ActiveSG blocks or challenges the request, or changes its format, the
    script stops and tells you. It does not try to get around any checks.

Environment variables (GitHub Actions secrets):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

SG = ZoneInfo("Asia/Singapore")

BASE = "https://activesg.gov.sg"
API = f"{BASE}/api/trpc/schedule.listAvailable"
VENUE_ID = "pJtsNwSdC2fgSg5oWPdf1"
ACTIVITY_ID = "B0KovYOcQun1mA4VowDq0"
VENUE_NAME = "Kallang Tennis Centre"

INSTANT_DAYS = 12          # dates open for instant booking 12 days ahead...
RELEASE_HOUR = 12          # ...at 12pm Singapore time
RELEASE_BUFFER_MIN = 15    # wait this long after 12pm before counting the new date
FAIL_ALERT_AFTER = 5       # Telegram warning after this many failed checks in a row

STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
STATE_PATH = os.path.join(STATE_DIR, "activesg.json")
HEALTH_PATH = os.path.join(STATE_DIR, "activesg_health.json")


class Transient(Exception):
    """Network trouble or a server error - worth retrying next run."""


class Blocked(Exception):
    """ActiveSG refused the request or returned something that isn't data."""


def telegram_send(text: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=15,
        )
        if r.status_code != 200:
            print(f"Telegram send failed: {r.status_code} {r.text}")
    except Exception as e:
        print(f"Telegram send error: {e}")


def fetch() -> dict:
    params = {
        "input": json.dumps(
            {"json": {"venueId": VENUE_ID, "activityId": ACTIVITY_ID}},
            separators=(",", ":"),
        )
    }
    headers = {
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"{BASE}/facility-bookings/activities/{ACTIVITY_ID}/venues/{VENUE_ID}/timeslots"
        ),
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        ),
    }
    last_error = None
    for attempt in range(2):
        try:
            r = requests.get(API, params=params, headers=headers, timeout=30)
        except requests.RequestException as e:
            last_error = Transient(str(e))
            time.sleep(3)
            continue
        if r.status_code >= 500:
            last_error = Transient(f"HTTP {r.status_code}")
            time.sleep(3)
            continue
        ctype = r.headers.get("content-type", "").lower()
        if r.status_code in (401, 403, 429) or "json" not in ctype:
            raise Blocked(f"HTTP {r.status_code}, content-type '{ctype}'")
        r.raise_for_status()
        return r.json()
    raise last_error


def parse_response(data: dict):
    """Returns ({date: {"HH:MM": [court ids]}} for instant dates, set of other dates)."""
    entries = data["result"]["data"]["json"]
    instant: dict = {}
    other: set = set()
    for date_str, info in entries:
        if info.get("type") != "instant":
            other.add(date_str)  # ballot stage - not bookable yet
            continue
        slots = {}
        for ts in info.get("timeslots", []):
            hhmm = datetime.fromtimestamp(ts["start"] / 1000, SG).strftime("%H:%M")
            slots[hhmm] = sorted(s["id"] for s in ts.get("subvenues", []))
        instant[date_str] = slots
    return instant, other


def window_end(now: datetime):
    minutes = now.hour * 60 + now.minute
    released = minutes >= RELEASE_HOUR * 60 + RELEASE_BUFFER_MIN
    days = INSTANT_DAYS if released else INSTANT_DAYS - 1
    return now.date() + timedelta(days=days)


def build_state(instant: dict, other: set, now: datetime) -> dict:
    """Every date in today's instant-booking window, with {} for fully booked days."""
    state = {}
    day = now.date()
    end = window_end(now)
    while day <= end:
        key = day.isoformat()
        if key not in other:
            state[key] = instant.get(key, {})
        day += timedelta(days=1)
    return state


def diff_new_courts(old: dict, new: dict) -> list:
    """[(date, "HH:MM", number of newly free courts)] for dates already tracked."""
    out = []
    for day, slots in new.items():
        if day not in old:
            continue  # date just opened (12pm release) - routine, not a release
        for hhmm, courts in slots.items():
            fresh = set(courts) - set(old[day].get(hhmm, []))
            if fresh:
                out.append((day, hhmm, len(fresh)))
    return sorted(out)


def format_alert(new_slots: list) -> str:
    lines = [f"🎾 ActiveSG - {VENUE_NAME}: court(s) just released:"]
    for day, hhmm, n in new_slots:
        label = datetime.fromisoformat(day).strftime("%a %d %b")
        lines.append(f"  • {label} {hhmm} ({n} court{'s' if n > 1 else ''})")
    first_day = new_slots[0][0]
    link = (
        f"{BASE}/facility-bookings/activities/{ACTIVITY_ID}/venues/{VENUE_ID}/timeslots"
        f"?entry=venue_list&activityId={ACTIVITY_ID}&venueId={VENUE_ID}&date={first_day}"
    )
    return "\n".join(lines) + f"\n\nBook now: {link}"


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except json.JSONDecodeError:
            pass
    return default


def save_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)


def record_failure(health: dict, reason: str) -> None:
    health["fails"] = health.get("fails", 0) + 1
    print(f"ActiveSG check failed ({health['fails']} in a row): {reason}")
    if health["fails"] >= FAIL_ALERT_AFTER and not health.get("alerted"):
        telegram_send(
            "⚠️ ActiveSG monitor can't read court availability right now.\n"
            f"Reason: {reason}\n\n"
            "It keeps retrying, and you'll get one message when it recovers. "
            "If this keeps happening, ActiveSG may be blocking or have changed "
            "its site."
        )
        health["alerted"] = True
    save_json(HEALTH_PATH, health)


def main() -> None:
    now = datetime.now(SG)
    health = load_json(HEALTH_PATH, {"fails": 0})

    try:
        instant, other = parse_response(fetch())
    except Blocked as e:
        record_failure(health, f"blocked or challenged ({e})")
        return
    except Transient as e:
        record_failure(health, f"network or server trouble ({e})")
        return
    except Exception as e:  # unexpected format
        record_failure(health, f"unexpected response format ({type(e).__name__}: {e})")
        return

    new_state = build_state(instant, other, now)
    old_state = load_json(STATE_PATH, {})
    first_run = not old_state

    if health.get("alerted"):
        telegram_send("✅ ActiveSG monitor is reading court availability again.")
    save_json(HEALTH_PATH, {"fails": 0})

    new_slots = [] if first_run else diff_new_courts(old_state, new_state)
    save_json(STATE_PATH, new_state)

    if new_slots:
        text = format_alert(new_slots)
        telegram_send(text)
        print("Sent alert:\n" + text)
    else:
        print("No new courts this run." if not first_run else "Baseline saved.")


if __name__ == "__main__":
    main()
