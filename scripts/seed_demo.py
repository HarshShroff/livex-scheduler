"""Seed a cal.com account with demo bookings (Marvel attendees and unique plus-addresses).

  python scripts/seed_demo.py                 # dry run: prints the plan, creates nothing
    DEMO_EMAIL=you@your-real-domain.com python scripts/seed_demo.py --apply
    DEMO_EMAIL=you@your-real-domain.com python scripts/seed_demo.py --cleanup --apply

Set DEMO_EMAIL in .env or pass --email. Every attendee gets a unique +demo- alias that delivers to that inbox.
Cleanup searches for those exact aliases, so use the same base email when cleaning up. Uses the same .env and
client as the assistant.
"""
import argparse
import os
import re
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scheduler.calcom import CalComClient, CalComError  # noqa: E402
from scheduler.config import Settings  # noqa: E402
from scheduler.timeutil import get_zone, human, parse_iso  # noqa: E402

NOTE = "[demo seed]"
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PEOPLE = [
    "Tony Stark", "Steve Rogers", "Natasha Romanoff", "Bruce Banner",
    "Wanda Maximoff", "Peter Parker", "Carol Danvers", "Stephen Strange",
]


def demo_addresses(base_email):
    base_email = base_email.strip()
    if not EMAIL_RE.fullmatch(base_email):
        raise ValueError("DEMO_EMAIL must be a deliverable email address.")
    local, domain = base_email.rsplit("@", 1)
    return {
        name: f"{local}+demo-{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}@{domain}"
        for name in PEOPLE
    }


def pick_event_type(cal, wanted):
    ets = [e for e in cal.event_types() if not e["hidden"]]
    if not ets:
        sys.exit("No visible event types on this account. Create one in cal.com first.")
    if wanted:
        for e in ets:
            if str(e["id"]) == wanted or wanted.lower() in e["title"].lower():
                return e
        sys.exit(f"No event type matching '{wanted}'. Have: " + ", ".join(f"{e['id']}:{e['title']}" for e in ets))
    return ets[0]


def plan_slots(cal, et, tz_name, days, count, now=None):
    start = (now or datetime.now(timezone.utc)) + timedelta(hours=2)
    tz = get_zone(tz_name)
    today = start.astimezone(tz).date()
    days_until_monday = (7 - today.weekday()) % 7 or 7
    monday = today + timedelta(days=days_until_monday)
    monday_end = datetime.combine(monday + timedelta(days=1), time.min, tz)
    end = max(start + timedelta(days=days), monday_end)
    slots = cal.slots(et["id"], start, end, tz_name)
    by_day = {}
    for s in slots:
        d = parse_iso(s["start"]).astimezone(tz)
        if d.weekday() < 5 and 9 <= d.hour < 17:
            by_day.setdefault(d.date(), []).append(s["start"])
    today_slots = sorted(by_day.get(today, []))
    monday_slots = sorted(by_day.get(monday, []))
    requested = min(max(count, 0), len(PEOPLE))
    if not requested or not today_slots:
        return []

    picked = [today_slots[0]]
    remaining = requested - 1
    if remaining:
        min_stride = max(1, ((et.get("length_minutes") or 30) + 29) // 30)
        stride = max(min_stride, 3)
        while stride > min_stride and (len(monday_slots) - 1) // stride + 1 < remaining:
            stride -= 1
        monday_picks = monday_slots[::stride][:remaining]
        if len(monday_picks) < remaining:
            return []
        picked.extend(monday_picks)
    return sorted(picked)


def seeded(cal, addresses):
    known_addresses = {email.lower() for email in addresses.values()}
    items, _ = cal.list_bookings(status="upcoming")
    out = []
    for b in items:
        if any(a["email"] and a["email"].lower() in known_addresses for a in b["attendees"]):
            out.append(b)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--event-type", default="")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--count", type=int, default=6)
    ap.add_argument("--email", default="", help="base inbox for attendee plus-addresses (overrides DEMO_EMAIL)")
    ap.add_argument("--force", action="store_true", help="seed even if demo bookings already exist")
    a = ap.parse_args()
    s = Settings.from_env()
    if not s.cal_api_key:
        sys.exit("CAL_API_KEY is not set (put it in .env).")
    base_email = a.email.strip() or os.environ.get("DEMO_EMAIL", "").strip()
    if not base_email:
        if a.apply or a.cleanup:
            sys.exit("Set DEMO_EMAIL in .env or pass --email for apply/cleanup runs.")
        base_email = "demo@example.invalid"
    try:
        addresses = demo_addresses(base_email)
    except ValueError as e:
        sys.exit(str(e))
    cal = CalComClient(s)
    tz = get_zone(s.user_timezone)

    if a.cleanup:
        found = seeded(cal, addresses)
        for b in found:
            who = ", ".join(x["name"] for x in b["attendees"])
            print(("cancel " if a.apply else "would cancel ") + f"{b['title']} with {who} at {human(b['start'], tz)}")
            if a.apply:
                cal.cancel_booking(b["uid"], "demo cleanup")
        print(f"{len(found)} seeded bookings" + (" cancelled." if a.apply else ". Re-run with --apply to cancel."))
        return

    et = pick_event_type(cal, a.event_type)
    print(f"Event type: {et['id']} {et['title']} ({et['length_minutes']} min), timezone {s.user_timezone}")
    already = seeded(cal, addresses)
    if already and not a.force:
        sys.exit(f"{len(already)} demo bookings already exist for {base_email}. Run --cleanup --apply first "
                 "(or --force to add more).")
    existing = {(x["email"].lower(), b["start"]) for b in already for x in b["attendees"]}
    starts = plan_slots(cal, et, s.user_timezone, a.days, min(a.count, len(PEOPLE)))
    if not starts:
        sys.exit("Could not find one open slot today and the rest on next Monday; check availability in cal.com.")
    made = 0
    for name, start in zip(PEOPLE, starts):
        email = addresses[name]
        when = human(start, tz)
        if (email.lower(), start) in existing:
            print(f"skip (already booked) {name} {when}")
            continue
        if not a.apply:
            print(f"would book {name} <{email}> {when}")
            continue
        try:
            cal.create_booking(et["id"], parse_iso(start), name, email, s.user_timezone, None, NOTE)
            print(f"booked {name} <{email}> {when}")
            made += 1
        except CalComError as e:
            print(f"FAILED {name} {when}: {e.message}")
    print(f"{made} created." if a.apply else "Dry run only. Re-run with --apply to create.")


if __name__ == "__main__":
    main()
