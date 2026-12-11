"""Tools the model can call. This layer owns correctness; the prompt only owns tone.

Guarantees enforced in code (not by asking the model nicely):
- times are interpreted in the session timezone and converted to UTC here
- DST gaps/overlaps, past times and unknown event types are rejected with a message the model can relay
- bookings are re-checked against live availability right before writing, and a taken slot comes back with
  nearby alternatives instead of a bare error
- creating the same booking twice (same attendee + start) is a no-op, not a double booking
- cancel/reschedule need an explicit confirmation on a *later* user turn than the one that asked for it
- an unknown write outcome (timeout) tells the model to verify via list_bookings before retrying
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .calcom import CalComClient, CalComError
from .session import Session
from .timeutil import (TimeError, day_bounds_utc, get_zone, human, local, parse_day, parse_iso, to_utc, utc_z)

UTC = timezone.utc
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_SLOTS_RETURNED = 64
MAX_SLOTS_PER_DAY = 16
LOOKAHEAD_DAYS = 14

TOOL_SPECS: list[dict] = [
    {
        "name": "list_event_types",
        "description": "List the user's bookable event types (id, title, length). Call before booking if the event type "
                       "is not already known.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "find_available_slots",
        "description": "Find open time slots for an event type between two local times. Dates without a time mean the "
                       "whole day (end date inclusive). Pass reschedule_booking_uid when looking for a new time for an "
                       "existing booking so its current slot counts as free. If nothing is open, the result includes "
                       "the next open slots in the following two weeks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer"},
                "start": {"type": "string", "description": "Local ISO 8601, e.g. 2026-12-17 or 2026-12-17T12:00"},
                "end": {"type": "string", "description": "Local ISO 8601; a bare date includes that whole day"},
                "duration_minutes": {"type": "integer", "description": "Only for event types with several lengths"},
                "reschedule_booking_uid": {"type": "string"},
            },
            "required": ["event_type_id", "start", "end"],
        },
    },
    {
        "name": "list_bookings",
        "description": "List the user's bookings in a local date range. Default status is upcoming. A bare end date "
                       "includes that whole day.",
        "input_schema": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "Local ISO date/time. Omit for 'from now'"},
                "end": {"type": "string", "description": "Local ISO date/time. Omit for no upper bound"},
                "status": {"type": "string", "enum": ["upcoming", "past", "cancelled", "unconfirmed"]},
                "attendee_email": {"type": "string"},
            },
        },
    },
    {
        "name": "create_booking",
        "description": "Book an event. Needs the attendee's real name and email (never invent them) and a start time "
                       "that is open. When event type and exact start are known, attendee details may be omitted to check "
                       "for overlaps first. Re-checks availability before writing and returns alternatives if the slot is "
                       "gone. If it overlaps an existing booking, explain the conflict and wait for confirmation before "
                       "retrying with confirmed=true.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer"},
                "start": {"type": "string", "description": "Local ISO 8601, or with an explicit offset / Z"},
                "attendee_name": {"type": "string", "description": "Required before creating; may be omitted for overlap preflight"},
                "attendee_email": {"type": "string", "description": "Required before creating; may be omitted for overlap preflight"},
                "attendee_timezone": {"type": "string", "description": "IANA name; defaults to the user's timezone"},
                "duration_minutes": {"type": "integer"},
                "notes": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
            "required": ["event_type_id", "start"],
        },
    },
    {
        "name": "reschedule_booking",
        "description": "Move an existing booking to a new start time. Tell the user the old and new time and get their yes "
                       "in a message BEFORE calling with confirmed=true. A call made in the same turn that first "
                       "surfaced the booking returns confirmation_required.",
        "input_schema": {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "new_start": {"type": "string", "description": "Local ISO 8601, or with an explicit offset / Z"},
                "reason": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
            "required": ["booking_uid", "new_start"],
        },
    },
    {
        "name": "cancel_booking",
        "description": "Cancel a booking. Tell the user exactly what will be cancelled and get their yes in a message BEFORE "
                       "calling with confirmed=true. A call made in the same turn that first surfaced the booking "
                       "returns confirmation_required.",
        "input_schema": {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "reason": {"type": "string"},
                "confirmed": {"type": "boolean"},
            },
            "required": ["booking_uid"],
        },
    },
    {
        "name": "set_timezone",
        "description": "Change the timezone used to read and show times for this conversation (e.g. the user is travelling).",
        "input_schema": {
            "type": "object",
            "properties": {"timezone": {"type": "string", "description": "IANA name, e.g. Europe/London"}},
            "required": ["timezone"],
        },
    },
]


def _err(code: str, message: str, **extra) -> dict:
    return {"ok": False, "error": code, "message": message, **extra}


class Toolbox:
    def __init__(self, cal: CalComClient, clock: Callable[[], datetime] | None = None):
        self.cal = cal
        self.clock = clock or (lambda: datetime.now(UTC))

    # ------------------------------------------------------------------ dispatch
    def run(self, session: Session, name: str, args: dict) -> dict:
        fn = getattr(self, f"_t_{name}", None)
        if fn is None:
            return _err("unknown_tool", f"No tool called '{name}'.")
        try:
            return fn(session, **args)
        except TimeError as e:
            return _err("bad_time", str(e))
        except CalComError as e:
            return e.as_dict()
        except TypeError as e:  # wrong/missing arguments from the model
            return _err("bad_arguments", f"Invalid arguments for {name}: {e}")
        except Exception as e:  # never let a tool bug leave the transcript with an unanswered tool_use
            return _err("internal_error", f"{name} failed unexpectedly ({type(e).__name__}).")

    # ------------------------------------------------------------------ helpers
    def _event_types(self, s: Session, refresh: bool = False) -> list[dict]:
        if s.event_types is None or refresh:
            s.event_types = [e for e in self.cal.event_types() if not e["hidden"]]
        return s.event_types

    def _event_type(self, s: Session, event_type_id: int) -> dict | None:
        for refresh in (False, True):
            for e in self._event_types(s, refresh):
                if e["id"] == event_type_id:
                    return e
        return None

    def _range(self, s: Session, start: str | None, end: str | None):
        """Local strings -> (start_utc, end_utc). Bare end date = end of that day."""
        tz = s.tz
        now = self.clock()
        a = to_utc(start, tz) if start and "T" in start else (day_bounds_utc(parse_day(start), tz)[0] if start else now)
        if end:
            b = to_utc(end, tz) if "T" in end else day_bounds_utc(parse_day(end), tz)[1]
        else:
            b = None
        if b is not None and b <= a:
            raise TimeError("The end of the range must be after its start.")
        return a, b

    def _fmt_slots(self, slots: list[dict], tz) -> dict:
        by_day: dict[str, list[str]] = {}
        for sl in slots:
            d = local(sl["start"], tz)
            by_day.setdefault(f"{d:%a %Y-%m-%d}", []).append(d.isoformat(timespec="minutes"))
        total = len(slots)
        thinned = False
        for day, lst in by_day.items():
            if len(lst) > MAX_SLOTS_PER_DAY:
                step = len(lst) / MAX_SLOTS_PER_DAY
                by_day[day] = [lst[int(i * step)] for i in range(MAX_SLOTS_PER_DAY)]
                thinned = True
        shown = sum(len(v) for v in by_day.values())
        if shown > MAX_SLOTS_RETURNED:
            keep, out = MAX_SLOTS_RETURNED, {}
            for day, lst in by_day.items():
                if keep <= 0:
                    break
                out[day] = lst[:keep]
                keep -= len(out[day])
            by_day, thinned = out, True
        return {"slots_by_day": by_day, "total_slots": total, "thinned": thinned}

    def _alternatives(self, s: Session, et: dict, around: datetime, duration: int | None,
                      reschedule_uid: str | None = None, n: int = 5) -> list[str]:
        lo = max(around - timedelta(days=1), self.clock())
        hi = around + timedelta(days=3)
        try:
            slots = self.cal.slots(et["id"], lo, hi, s.tz_name, duration, reschedule_uid)
        except CalComError:
            return []
        slots.sort(key=lambda x: abs((parse_iso(x["start"]) - around).total_seconds()))
        near = sorted(slots[:n], key=lambda x: x["start"])
        return [local(x["start"], s.tz).isoformat(timespec="minutes") for x in near]

    def _booking_view(self, b: dict, tz) -> dict:
        v = {"uid": b["uid"], "title": b["title"], "status": b["status"],
             "start_local": human(b["start"], tz), "start_iso_local": local(b["start"], tz).isoformat(timespec="minutes"),
             "start_utc": b["start"], "duration_minutes": b["duration_minutes"],
             "attendees": [f"{a['name']} <{a['email']}>" for a in b["attendees"]], "event_type_id": b["event_type_id"]}
        if b.get("location"):
            v["location"] = b["location"]
        if b.get("rescheduled_from_uid"):
            v["rescheduled_from_uid"] = b["rescheduled_from_uid"]
        return v

    def _find_booking(self, uid: str) -> dict | None:
        items, _ = self.cal.list_bookings(status=None, booking_uid=uid)
        return next((b for b in items if b["uid"] == uid), None)

    def _confirm_gate(self, s: Session, uid: str, summary: str, confirmed: bool) -> dict | None:
        """Cancel/reschedule need a human turn between the model learning about the booking and the write.

        A booking the model first saw in an earlier user turn (it listed it, described the change, and the user has
        since replied) passes with confirmed=true. A booking surfaced in the *current* turn does not, so one user
        message (or text injected into a booking title/notes) can never find-and-change a booking in a single step.
        """
        seen = s.seen.get(uid)
        if confirmed and seen is not None and s.user_turn > seen:
            return None
        s.seen[uid] = s.user_turn
        return _err("confirmation_required",
                    f"Not done. Describe this change to the user and wait for their answer: {summary}. Do not retry "
                    f"in this turn. If they clearly say yes in their next message, call again with confirmed=true.")

    def _overlapping_bookings(self, start: datetime, end: datetime, exclude_uid: str | None = None) -> list[dict]:
        items, _ = self.cal.list_bookings(status="upcoming", max_items=1000)
        return [b for b in items if b["uid"] != exclude_uid
                and parse_iso(b["start"]) < end and start < parse_iso(b["end"])]

    def _overlap_confirmation(self, s: Session, action: str, conflicts: list[dict], confirmed: bool) -> dict | None:
        conflict_uids = ",".join(sorted(b["uid"] for b in conflicts))
        key = f"overlap:{action}:{conflict_uids}"
        for pending_key, warning_turn in tuple(s.overlap_warnings.items()):
            if s.user_turn - warning_turn > 1:
                del s.overlap_warnings[pending_key]
        seen = s.overlap_warnings.get(key)
        if confirmed and seen == s.user_turn - 1:
            del s.overlap_warnings[key]
            return None

        s.overlap_warnings[key] = s.user_turn
        details = []
        for booking in conflicts:
            who = ", ".join(a["name"] for a in booking["attendees"])
            details.append(f"'{booking['title']}' with {who} at {human(booking['start'], s.tz)}")
        return _err("overlap_confirmation_required",
                    "Not done. The requested time overlaps " + "; ".join(details) + ". Tell the user and ask "
                    "whether they still want to proceed. Do not retry in this turn. If they clearly say yes in their "
                    "next message, retry with confirmed=true.",
                    overlapping_bookings=[self._booking_view(b, s.tz) for b in conflicts])

    # ------------------------------------------------------------------ tools
    def _t_set_timezone(self, s: Session, timezone: str) -> dict:
        get_zone(timezone)
        s.tz_name = timezone
        return {"ok": True, "timezone": timezone}

    def _t_list_event_types(self, s: Session) -> dict:
        ets = self._event_types(s, refresh=True)
        if not ets:
            return _err("no_event_types", "The cal.com account has no bookable event types. Create one in cal.com first.")
        return {"ok": True, "event_types": ets}

    def _t_find_available_slots(self, s: Session, event_type_id: int, start: str, end: str,
                                duration_minutes: int | None = None, reschedule_booking_uid: str | None = None) -> dict:
        et = self._event_type(s, event_type_id)
        if et is None:
            return _err("unknown_event_type", f"No event type with id {event_type_id}.",
                        valid_event_types=[{"id": e["id"], "title": e["title"]} for e in self._event_types(s)])
        a, b = self._range(s, start, end)
        now = self.clock()
        if b is not None and b <= now:
            return _err("bad_time", "That range is entirely in the past.")
        if b is None:
            return _err("bad_time", "An end date is required.")
        a = max(a, now)
        if b - a > timedelta(days=31):
            return _err("range_too_large", "Ask for at most a month at a time.")
        slots = self.cal.slots(event_type_id, a, b, s.tz_name, duration_minutes, reschedule_booking_uid)
        if slots:
            return {"ok": True, "timezone": s.tz_name, **self._fmt_slots(slots, s.tz)}
        nxt = self.cal.slots(event_type_id, b, b + timedelta(days=LOOKAHEAD_DAYS), s.tz_name, duration_minutes,
                             reschedule_booking_uid)
        out: dict[str, Any] = {"ok": True, "timezone": s.tz_name, "slots_by_day": {}, "total_slots": 0,
                               "message": "No open slots in that range."}
        if nxt:
            out["next_available"] = self._fmt_slots(nxt[:12], s.tz)["slots_by_day"]
        else:
            out["next_available"] = {}
            out["message"] += f" Nothing in the following {LOOKAHEAD_DAYS} days either."
        return out

    def _t_list_bookings(self, s: Session, start: str | None = None, end: str | None = None,
                         status: str = "upcoming", attendee_email: str | None = None) -> dict:
        a, b = self._range(s, start, end)
        after = a if (start or status in ("upcoming", "unconfirmed")) else None
        items, truncated = self.cal.list_bookings(status=status, after_start=after, before_end=b,
                                                  attendee_email=attendee_email)
        views = [self._booking_view(x, s.tz) for x in items]
        for x in items:
            s.seen[x["uid"]] = s.user_turn
        return {"ok": True, "timezone": s.tz_name, "count": len(views), "truncated": truncated, "bookings": views}

    def _t_create_booking(self, s: Session, event_type_id: int, start: str, attendee_name: str | None = None,
                          attendee_email: str | None = None,
                          attendee_timezone: str | None = None, duration_minutes: int | None = None,
                          notes: str | None = None, confirmed: bool = False) -> dict:
        name, email = (attendee_name or "").strip(), (attendee_email or "").strip()
        et = self._event_type(s, event_type_id)
        if et is None:
            return _err("unknown_event_type", f"No event type with id {event_type_id}.",
                        valid_event_types=[{"id": e["id"], "title": e["title"]} for e in self._event_types(s)])
        length = duration_minutes or et["length_minutes"]
        if duration_minutes and duration_minutes != et["length_minutes"] and duration_minutes not in et["length_options"]:
            return _err("bad_duration", f"'{et['title']}' is {et['length_minutes']} min"
                        + (f" (also {et['length_options']})" if et["length_options"] else "") + ".")
        start_utc = to_utc(start, s.tz)
        now = self.clock()
        if start_utc <= now:
            return _err("time_in_past", f"{human(start_utc, s.tz)} has already passed.")
        end_utc = start_utc + timedelta(minutes=length)
        # idempotency: same attendee + same start already booked -> report it, do not book again
        if EMAIL_RE.match(email):
            existing, _ = self.cal.list_bookings(status="upcoming", after_start=start_utc - timedelta(minutes=1),
                                                 before_end=end_utc + timedelta(minutes=1), attendee_email=email)
            for b in existing:
                if b["start"] == utc_z(start_utc) and b["status"] in ("accepted", "pending"):
                    return {"ok": True, "already_booked": True, "booking": self._booking_view(b, s.tz),
                            "message": "This exact booking already exists; nothing new was created."}
        overlaps = self._overlapping_bookings(start_utc, end_utc)
        if overlaps:
            gate = self._overlap_confirmation(
                s, f"create:{event_type_id}:{utc_z(start_utc)}:{length}", overlaps, confirmed)
            if gate:
                return gate
        if not name:
            return _err("missing_attendee_name", "Ask the user for the attendee's name.")
        if not email:
            return _err("missing_attendee_email", "Ask the user for the attendee's email address.")
        if not EMAIL_RE.match(email):
            return _err("invalid_attendee_email", f"'{email}' is not a valid email address. Ask the user for the real one.")
        att_tz = attendee_timezone or s.tz_name
        get_zone(att_tz)
        # live availability check, with alternatives if taken
        open_slots = self.cal.slots(event_type_id, start_utc, end_utc, s.tz_name, duration_minutes)
        if utc_z(start_utc) not in {x["start"] for x in open_slots}:
            alts = self._alternatives(s, et, start_utc, duration_minutes)
            return _err("slot_unavailable", f"{human(start_utc, s.tz)} is not open.", alternatives=alts)
        try:
            b = self.cal.create_booking(event_type_id, start_utc, name, email, att_tz, duration_minutes, notes)
        except CalComError as e:
            if e.status == 400 and re.search(r"already has booking|not available|conflict", e.message, re.I):
                alts = self._alternatives(s, et, start_utc, duration_minutes)
                return _err("slot_unavailable", "That slot was just taken.", alternatives=alts)
            if e.outcome_unknown:
                d = e.as_dict()
                d["message"] += " The booking may or may not exist: call list_bookings before trying again."
                return d
            raise
        s.seen[b["uid"]] = s.user_turn
        return {"ok": True, "booking": self._booking_view(b, s.tz)}

    def _t_reschedule_booking(self, s: Session, booking_uid: str, new_start: str, reason: str | None = None,
                              confirmed: bool = False) -> dict:
        b = self._find_booking(booking_uid)
        if b is None:
            return _err("booking_not_found", f"No booking with uid {booking_uid}. Use list_bookings to find it.")
        if b["status"] not in ("accepted", "pending"):
            return _err("booking_not_active", f"That booking is {b['status']} and cannot be rescheduled.")
        new_utc = to_utc(new_start, s.tz)
        if new_utc <= self.clock():
            return _err("time_in_past", f"{human(new_utc, s.tz)} has already passed.")
        if utc_z(new_utc) == b["start"]:
            return _err("same_time", "That is the time it already has.")
        new_end = new_utc + timedelta(minutes=b["duration_minutes"] or 30)
        overlaps = self._overlapping_bookings(new_utc, new_end, exclude_uid=booking_uid)
        if overlaps:
            gate = self._overlap_confirmation(
                s, f"reschedule:{booking_uid}:{utc_z(new_utc)}", overlaps, confirmed)
            if gate:
                return gate
        et = self._event_type(s, b["event_type_id"]) or {"id": b["event_type_id"], "title": b["title"]}
        open_slots = self.cal.slots(b["event_type_id"], new_utc, new_utc + timedelta(minutes=b["duration_minutes"] or 30),
                                    s.tz_name, None, booking_uid)
        if utc_z(new_utc) not in {x["start"] for x in open_slots}:
            alts = self._alternatives(s, et, new_utc, None, booking_uid)
            return _err("slot_unavailable", f"{human(new_utc, s.tz)} is not open.", alternatives=alts)
        who = ", ".join(a["name"] for a in b["attendees"])
        summary = f"move '{b['title']}' with {who} from {human(b['start'], s.tz)} to {human(new_utc, s.tz)}"
        gate = self._confirm_gate(s, booking_uid, summary, confirmed)
        if gate:
            return gate
        try:
            nb = self.cal.reschedule_booking(booking_uid, new_utc, reason)
        except CalComError as e:
            if e.status == 400 and re.search(r"already has booking|not available|conflict", e.message, re.I):
                return _err("slot_unavailable", "That slot was just taken.",
                            alternatives=self._alternatives(s, et, new_utc, None, booking_uid))
            if e.outcome_unknown:
                d = e.as_dict()
                d["message"] += " The change may or may not have happened: call list_bookings before trying again."
                return d
            raise
        s.seen[nb["uid"]] = s.user_turn
        return {"ok": True, "booking": self._booking_view(nb, s.tz), "previous_start": human(b["start"], s.tz)}

    def _t_cancel_booking(self, s: Session, booking_uid: str, reason: str | None = None,
                          confirmed: bool = False) -> dict:
        b = self._find_booking(booking_uid)
        if b is None:
            return _err("booking_not_found", f"No booking with uid {booking_uid}. Use list_bookings to find it.")
        if b["status"] == "cancelled":
            return {"ok": True, "already_cancelled": True, "message": "It was already cancelled."}
        who = ", ".join(a["name"] for a in b["attendees"])
        summary = f"cancel '{b['title']}' with {who} on {human(b['start'], s.tz)}"
        gate = self._confirm_gate(s, booking_uid, summary, confirmed)
        if gate:
            return gate
        try:
            self.cal.cancel_booking(booking_uid, reason)
        except CalComError as e:
            if e.outcome_unknown:
                d = e.as_dict()
                d["message"] += " The cancellation may or may not have happened: call list_bookings to check."
                return d
            raise
        return {"ok": True, "cancelled": {"title": b["title"], "was": human(b["start"], s.tz), "attendees": who}}
