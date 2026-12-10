import pytest
from zoneinfo import ZoneInfo

from scheduler.timeutil import TimeError, day_bounds_utc, human, parse_day, to_utc, utc_z

NY = ZoneInfo("America/New_York")


def test_naive_is_local_and_converted_to_utc():
    assert utc_z(to_utc("2026-12-17T15:00", NY)) == "2026-12-17T20:00:00Z"   # EST
    assert utc_z(to_utc("2026-07-17T15:00", NY)) == "2026-07-17T19:00:00Z"   # EDT


def test_explicit_offset_and_z_win_over_session_tz():
    assert utc_z(to_utc("2026-12-17T15:00+01:00", NY)) == "2026-12-17T14:00:00Z"
    assert utc_z(to_utc("2026-12-17T15:00:00Z", NY)) == "2026-12-17T15:00:00Z"


def test_dst_gap_rejected():
    with pytest.raises(TimeError, match="does not exist"):
        to_utc("2027-03-14T02:30", NY)   # US spring forward


def test_dst_overlap_rejected():
    with pytest.raises(TimeError, match="happens twice"):
        to_utc("2026-11-01T01:30", NY)   # US fall back


def test_garbage_rejected():
    with pytest.raises(TimeError):
        to_utc("next thursday", NY)


def test_day_bounds_dst_day_is_25_hours():
    a, b = day_bounds_utc(parse_day("2026-11-01"), NY)
    assert (b - a).total_seconds() == 25 * 3600


def test_human_format():
    assert human("2026-12-17T20:00:00Z", NY) == "Thu Dec 17, 3:00 PM EST"
