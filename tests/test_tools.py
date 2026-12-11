from datetime import timedelta

import pytest

from scheduler.calcom import CalComError
from tests.conftest import NOW, booking_uid


def run(tb, s, name, **kw):
    return tb.run(s, name, kw)


# ---- reading -------------------------------------------------------------------------------------------
def test_list_bookings_for_a_local_day_in_user_tz(toolbox, session):
    r = run(toolbox, session, "list_bookings", start="2026-12-11", end="2026-12-11")
    assert r["ok"] and r["count"] == 2
    assert [b["start_local"] for b in r["bookings"]] == ["Fri Dec 11, 11:00 AM EST", "Fri Dec 11, 3:00 PM EST"]
    assert r["bookings"][0]["start_utc"] == "2026-12-11T16:00:00Z"
    assert r["bookings"][0]["location"].startswith("https://app.cal.com/video/")


def test_list_bookings_empty_day(toolbox, session):
    r = run(toolbox, session, "list_bookings", start="2026-12-12", end="2026-12-12")
    assert r["ok"] and r["count"] == 0


def test_slots_respect_existing_bookings_and_hours(toolbox, session):
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-11", end="2026-12-11")
    times = [x[11:16] for x in r["slots_by_day"]["Fri 2026-12-11"]]
    assert "09:00" in times and "16:30" in times
    assert "17:00" not in times
    assert "11:00" not in times and "11:30" not in times      # 60-min booking
    assert "15:00" not in times                               # 30-min booking
    assert r["slots_by_day"]["Fri 2026-12-11"][0].endswith("-05:00")


@pytest.mark.parametrize(("timezone", "first_slot", "eleven_am_available"), [
    ("Europe/Berlin", "2026-12-11T15:00+01:00", False),
    ("America/Los_Angeles", "2026-12-11T06:00-08:00", True),
])
def test_slots_follow_session_timezone_and_host_availability(toolbox, session, cal_state, timezone, first_slot,
                                                             eleven_am_available):
    session.tz_name = timezone
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-11", end="2026-12-11")

    friday = r["slots_by_day"]["Fri 2026-12-11"]
    assert friday[0] == first_slot
    assert any(slot.startswith("2026-12-11T11:") for slot in friday) is eleven_am_available
    assert cal_state.requests[-1]["params"]["timeZone"] == timezone


def test_slots_over_two_weeks_are_thinned_and_flagged(toolbox, session):
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-11", end="2026-12-31")
    assert r["ok"] and r["thinned"] and r["total_slots"] > sum(len(v) for v in r["slots_by_day"].values())
    assert sum(len(v) for v in r["slots_by_day"].values()) <= 64


def test_slots_none_returns_next_available(toolbox, session):
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-12", end="2026-12-13")  # weekend
    assert r["ok"] and r["total_slots"] == 0 and r["next_available"]
    assert "Mon 2026-12-14" in r["next_available"]


def test_slots_unknown_event_type(toolbox, session):
    r = run(toolbox, session, "find_available_slots", event_type_id=9, start="2026-12-11", end="2026-12-11")
    assert r["error"] == "unknown_event_type" and r["valid_event_types"]


def test_slots_in_the_past_rejected(toolbox, session):
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-01", end="2026-12-02")
    assert r["error"] == "bad_time"


# ---- booking -------------------------------------------------------------------------------------------
def book(tb, s, start="2026-12-11T14:00", **kw):
    args = dict(event_type_id=1001, start=start, attendee_name="Pepper Potts", attendee_email="pepper@stark.com")
    args.update(kw)
    return tb.run(s, "create_booking", args)


def test_book_happy_path_sends_utc_and_attendee_tz(toolbox, session, cal_state):
    r = book(toolbox, session)
    assert r["ok"] and r["booking"]["start_local"] == "Fri Dec 11, 2:00 PM EST"
    assert r["booking"]["location"].startswith("https://app.cal.com/video/")
    post = [x for x in cal_state.requests if x["method"] == "POST"][-1]["body"]
    assert post["start"] == "2026-12-11T19:00:00Z"
    assert post["attendee"] == {"name": "Pepper Potts", "email": "pepper@stark.com", "timeZone": "America/New_York",
                                "language": "en"}
    assert post["eventTypeId"] == 1001


def test_book_for_attendee_in_other_timezone(toolbox, session, cal_state):
    book(toolbox, session, attendee_timezone="Europe/London")
    post = [x for x in cal_state.requests if x["method"] == "POST"][-1]["body"]
    assert post["attendee"]["timeZone"] == "Europe/London"


def test_book_rejects_bad_email_without_calling_api(toolbox, session, cal_state):
    r = book(toolbox, session, attendee_email="dana at example")
    assert r["error"] == "invalid_attendee_email"
    assert not [x for x in cal_state.requests if x["method"] == "POST"]


def test_book_rejects_blank_name(toolbox, session):
    assert book(toolbox, session, attendee_name="  ")["error"] == "missing_attendee_name"


def test_book_in_the_past(toolbox, session):
    assert book(toolbox, session, start="2026-12-09T10:00")["error"] == "time_in_past"


def test_book_unknown_timezone(toolbox, session):
    assert book(toolbox, session, attendee_timezone="Mars/Base")["error"] == "bad_time"


def test_book_dst_gap_is_a_clear_error(toolbox, session):
    session.tz_name = "America/New_York"
    r = book(toolbox, session, start="2027-03-14T02:30")
    assert r["error"] == "bad_time" and "does not exist" in r["message"]


def test_double_booking_gets_alternatives_not_a_write(toolbox, session, cal_state):
    r = book(toolbox, session, start="2026-12-11T15:00")      # existing 15:00 Roadmap sync
    assert r["error"] == "overlap_confirmation_required" and "Tony Stark" in r["message"]
    assert r["overlapping_bookings"][0]["uid"] == booking_uid(cal_state, "Roadmap sync")
    assert not [x for x in cal_state.requests if x["method"] == "POST"]


def test_booking_and_reschedule_warn_before_overlapping_a_meeting(toolbox, session, cal_state):
    session.user_turn = 1
    booking = book(toolbox, session, start="2026-12-11T15:00", attendee_name="Carol Danvers",
                   attendee_email="carol@example.com")
    assert booking["error"] == "overlap_confirmation_required"
    assert "Tony Stark" in booking["message"]
    assert not [request for request in cal_state.requests if request["method"] == "POST"]

    session.user_turn = 2
    uid = booking_uid(cal_state, "Roadmap sync")
    move = run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T11:30")
    assert move["error"] == "overlap_confirmation_required"
    assert "Thanos" in move["message"]
    assert not [request for request in cal_state.requests if request["path"].endswith("/reschedule")]


def test_booking_overlap_is_checked_before_missing_attendee_details(toolbox, session):
    overlap = toolbox.run(session, "create_booking", {"event_type_id": 1001, "start": "2026-12-11T15:00"})
    assert overlap["error"] == "overlap_confirmation_required" and "Tony Stark" in overlap["message"]

    missing_details = toolbox.run(session, "create_booking", {"event_type_id": 1001, "start": "2026-12-11T14:00"})
    assert missing_details["error"] == "missing_attendee_name"


def test_overlap_confirmation_requires_the_next_user_turn(toolbox, session):
    session.user_turn = 1
    kwargs = dict(start="2026-12-11T15:00", attendee_name="Carol Danvers", attendee_email="carol@example.com")
    first = book(toolbox, session, **kwargs)
    assert first["error"] == "overlap_confirmation_required"

    same_turn = book(toolbox, session, confirmed=True, **kwargs)
    assert same_turn["error"] == "overlap_confirmation_required"

    session.user_turn = 2
    confirmed = book(toolbox, session, confirmed=True, **kwargs)
    assert confirmed["error"] == "slot_unavailable"
    assert not session.overlap_warnings


def test_overlap_with_hour_long_booking_warns(toolbox, session):
    r = book(toolbox, session, start="2026-12-11T11:30")
    assert r["error"] == "overlap_confirmation_required" and "Thanos" in r["message"]


def test_outside_working_hours_rejected(toolbox, session):
    assert book(toolbox, session, start="2026-12-11T20:00")["error"] == "slot_unavailable"


def test_race_lost_between_check_and_write_still_returns_alternatives(toolbox, session, cal_state, cal, monkeypatch):
    real = cal.slots
    def stale(*a, **k):  # another booking appears after the overlap scan
        target = __import__("datetime").datetime(2026, 12, 11, 19, 0, tzinfo=__import__("datetime").timezone.utc)
        if a[1] == target:
            cal_state.add_booking("Sneaky", target, 30, 1001, "Natasha Romanoff", "natasha@example.com")
            return [{"start": "2026-12-11T19:00:00Z", "end": None}]
        return real(*a, **k)
    monkeypatch.setattr(cal, "slots", stale)
    r = book(toolbox, session, start="2026-12-11T14:00")
    assert r["error"] == "slot_unavailable" and "just taken" in r["message"]


def test_same_booking_twice_is_idempotent(toolbox, session, cal_state):
    first = book(toolbox, session)
    second = book(toolbox, session)
    assert first["ok"] and second["already_booked"]
    assert len([b for b in cal_state.bookings.values() if b["title"] == "30 Min Intro" and
                b["attendees"][0]["email"] == "pepper@stark.com"]) == 1


def test_wrong_duration_for_event_type(toolbox, session):
    assert book(toolbox, session, duration_minutes=45)["error"] == "bad_duration"


def test_write_timeout_reports_unknown_outcome(toolbox, session, cal, monkeypatch):
    def boom(*a, **k):
        raise CalComError("cal.com did not answer in time.", code="timeout", outcome_unknown=True)
    monkeypatch.setattr(cal, "create_booking", boom)
    r = book(toolbox, session)
    assert r["outcome_unknown"] and "list_bookings" in r["message"]


def test_api_outage_surfaces_as_structured_error(toolbox, session, cal_state):
    cal_state.faults.append({"match": "GET /v2/slots", "status": 503, "times": 9})
    r = book(toolbox, session)
    assert r["ok"] is False and r["error"] == "calcom_unavailable" and r["retryable"]


def test_bad_key_surfaces_auth_error(toolbox, session, cal):
    cal.s.cal_api_key = "wrong"
    r = run(toolbox, session, "list_bookings")
    assert r["error"] == "auth_failed"


def test_unexpected_tool_bug_is_contained(toolbox, session, monkeypatch):
    monkeypatch.setattr(toolbox, "_t_list_event_types", lambda s: 1 / 0)
    assert run(toolbox, session, "list_event_types")["error"] == "internal_error"


def test_bad_arguments_from_model_are_contained(toolbox, session):
    assert toolbox.run(session, "create_booking", {"nonsense": 1})["error"] == "bad_arguments"
    assert toolbox.run(session, "nope", {})["error"] == "unknown_tool"


# ---- cancel / reschedule confirmation ------------------------------------------------------------------
def test_cancel_needs_confirmation_on_a_later_turn(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")
    session.user_turn = 1
    r1 = run(toolbox, session, "cancel_booking", booking_uid=uid)
    assert r1["error"] == "confirmation_required" and "Tony Stark" in r1["message"]
    # model tries to self-confirm in the same turn: refused
    r2 = run(toolbox, session, "cancel_booking", booking_uid=uid, confirmed=True)
    assert r2["error"] == "confirmation_required"
    assert cal_state.bookings[uid]["status"] == "accepted"
    session.user_turn = 2   # user said "yes"
    r3 = run(toolbox, session, "cancel_booking", booking_uid=uid, confirmed=True, reason="clash")
    assert r3["ok"] and cal_state.bookings[uid]["status"] == "cancelled"
    assert cal_state.bookings[uid]["cancellationReason"] == "clash"


def test_confirmed_true_without_prior_ask_still_asks(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")
    session.user_turn = 1
    assert run(toolbox, session, "cancel_booking", booking_uid=uid, confirmed=True)["error"] == "confirmation_required"
    assert cal_state.bookings[uid]["status"] == "accepted"


def test_cancel_unknown_and_already_cancelled(toolbox, session, cal_state):
    assert run(toolbox, session, "cancel_booking", booking_uid="bk_nope")["error"] == "booking_not_found"
    uid = booking_uid(cal_state, "Roadmap sync")
    cal_state.bookings[uid]["status"] = "cancelled"
    assert run(toolbox, session, "cancel_booking", booking_uid=uid)["already_cancelled"]


def test_reschedule_flow_uses_reschedule_uid_and_confirms(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")                     # Fri 3:00 PM
    session.user_turn = 1
    r = run(toolbox, session, "find_available_slots", event_type_id=1001, start="2026-12-11", end="2026-12-11",
            reschedule_booking_uid=uid)
    assert "2026-12-11T15:00-05:00" in r["slots_by_day"]["Fri 2026-12-11"]   # own slot counts as free
    assert cal_state.requests[-1]["params"]["bookingUidToReschedule"] == uid
    r1 = run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T16:00")
    assert r1["error"] == "confirmation_required" and "3:00 PM" in r1["message"] and "4:00 PM" in r1["message"]
    session.user_turn = 2
    r2 = run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T16:00", confirmed=True,
             reason="conflict")
    assert r2["ok"] and r2["booking"]["start_local"] == "Fri Dec 11, 4:00 PM EST"
    assert cal_state.bookings[uid]["status"] == "cancelled"
    post = [x for x in cal_state.requests if x["path"].endswith("/reschedule")][-1]
    assert post["body"] == {"start": "2026-12-11T21:00:00Z", "reschedulingReason": "conflict"}


def test_rescheduled_booking_can_be_cancelled_after_one_confirmation(toolbox, session, cal_state):
    session.user_turn = 1
    first = book(toolbox, session, start="2026-12-11T14:00")
    second = book(toolbox, session, start="2026-12-11T14:30", attendee_name="Bruce Banner",
                  attendee_email="bruce@example.com")

    session.user_turn = 2
    assert run(toolbox, session, "reschedule_booking", booking_uid=first["booking"]["uid"],
               new_start="2026-12-11T16:00")["error"] == "confirmation_required"
    session.user_turn = 3
    moved_first = run(toolbox, session, "reschedule_booking", booking_uid=first["booking"]["uid"],
                      new_start="2026-12-11T16:00", confirmed=True)
    assert moved_first["ok"]
    first_new_uid = moved_first["booking"]["uid"]
    assert first_new_uid != first["booking"]["uid"]

    assert run(toolbox, session, "reschedule_booking", booking_uid=second["booking"]["uid"],
               new_start="2026-12-11T16:30")["error"] == "confirmation_required"
    session.user_turn = 4
    moved_second = run(toolbox, session, "reschedule_booking", booking_uid=second["booking"]["uid"],
                       new_start="2026-12-11T16:30", confirmed=True)
    assert moved_second["ok"]
    second_new_uid = moved_second["booking"]["uid"]

    same_turn_cancel = run(toolbox, session, "cancel_booking", booking_uid=second_new_uid, confirmed=True)
    assert same_turn_cancel["error"] == "confirmation_required"
    assert cal_state.bookings[second_new_uid]["status"] == "accepted"

    session.user_turn = 5
    first_cancel = run(toolbox, session, "cancel_booking", booking_uid=first_new_uid, confirmed=True)
    assert first_cancel["ok"]
    assert cal_state.bookings[first_new_uid]["status"] == "cancelled"


def test_reschedule_to_booked_slot_warns_about_overlap(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")
    r = run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T11:00")
    assert r["error"] == "overlap_confirmation_required" and "Thanos" in r["message"]


def test_reschedule_same_time_and_past(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")
    assert run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T15:00")["error"] == "same_time"
    assert run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-01T15:00")["error"] == "time_in_past"


def test_reschedule_cancelled_booking_refused(toolbox, session, cal_state):
    uid = booking_uid(cal_state, "Roadmap sync")
    cal_state.bookings[uid]["status"] = "cancelled"
    assert run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T16:00")["error"] == "booking_not_active"


# ---- timezone switching -------------------------------------------------------------------------------
def test_set_timezone_changes_how_times_are_read_and_shown(toolbox, session, cal_state):
    assert run(toolbox, session, "set_timezone", timezone="Europe/London")["ok"]
    r = book(toolbox, session, start="2026-12-11T14:00")      # now London time = 09:00 EST
    assert r["booking"]["start_local"] == "Fri Dec 11, 2:00 PM GMT"
    post = [x for x in cal_state.requests if x["method"] == "POST"][-1]["body"]
    assert post["start"] == "2026-12-11T14:00:00Z"
    assert run(toolbox, session, "set_timezone", timezone="Nowhere/City")["error"] == "bad_time"


def test_booking_listed_last_turn_can_be_cancelled_after_user_replies(toolbox, session, cal_state):
    """The natural flow: model lists + describes in prose (turn 1), user says yes (turn 2), model cancels."""
    uid = booking_uid(cal_state, "Roadmap sync")
    session.user_turn = 1
    assert run(toolbox, session, "list_bookings", start="2026-12-11", end="2026-12-11")["count"] == 2
    session.user_turn = 2
    assert run(toolbox, session, "cancel_booking", booking_uid=uid, confirmed=True)["ok"]
    assert cal_state.bookings[uid]["status"] == "cancelled"


def test_find_and_cancel_in_one_turn_is_blocked_even_with_confirmed_true(toolbox, session, cal_state):
    """Same turn as the listing = no human in between (also what a prompt injection in a booking title would need)."""
    uid = booking_uid(cal_state, "Roadmap sync")
    session.user_turn = 3
    run(toolbox, session, "list_bookings", start="2026-12-11", end="2026-12-11")
    r = run(toolbox, session, "cancel_booking", booking_uid=uid, confirmed=True)
    assert r["error"] == "confirmation_required" and cal_state.bookings[uid]["status"] == "accepted"
    r = run(toolbox, session, "reschedule_booking", booking_uid=uid, new_start="2026-12-11T16:00", confirmed=True)
    assert r["error"] == "confirmation_required" and cal_state.bookings[uid]["status"] == "accepted"
