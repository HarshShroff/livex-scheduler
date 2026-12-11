from datetime import datetime, timezone

from scripts.seed_demo import PEOPLE, demo_addresses, plan_slots, seeded


def test_demo_addresses_are_unique_plus_addresses():
    addresses = demo_addresses("demo@example.org")

    assert len(addresses) == len(PEOPLE)
    assert addresses["Tony Stark"] == "demo+demo-tony-stark@example.org"
    assert len(set(addresses.values())) == len(PEOPLE)


def test_seeded_only_finds_exact_demo_aliases():
    addresses = demo_addresses("demo@example.org")
    expected = {"attendees": [{"email": addresses["Tony Stark"]}]}
    unrelated = {"attendees": [{"email": "someone@example.org"}]}

    class FakeCal:
        def list_bookings(self, status):
            assert status == "upcoming"
            return [expected, unrelated], False

    assert seeded(FakeCal(), addresses) == [expected]


def test_plan_slots_puts_first_booking_today_and_the_rest_next_monday():
    class FakeCal:
        def slots(self, event_type_id, start, end, tz_name):
            assert event_type_id == 1001
            assert tz_name == "America/Los_Angeles"
            return [{"start": value} for value in (
                "2026-12-11T18:00:00Z",
                "2026-12-14T17:00:00Z",
                "2026-12-14T17:30:00Z",
                "2026-12-14T18:00:00Z",
                "2026-12-14T18:30:00Z",
                "2026-12-14T19:00:00Z",
                "2026-12-14T19:30:00Z",
                "2026-12-14T20:00:00Z",
            )]

    starts = plan_slots(FakeCal(), {"id": 1001, "length_minutes": 30}, "America/Los_Angeles", 7, 4,
                       now=datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc))

    assert starts == ["2026-12-11T18:00:00Z", "2026-12-14T17:00:00Z", "2026-12-14T18:30:00Z",
                      "2026-12-14T20:00:00Z"]