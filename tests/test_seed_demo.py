from scripts.seed_demo import PEOPLE, demo_addresses, seeded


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