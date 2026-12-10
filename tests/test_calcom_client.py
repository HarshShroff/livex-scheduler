import httpx
import pytest
from fastapi.testclient import TestClient

from mock_calcom.app import create_app
from scheduler.calcom import CalComClient, CalComError
from tests.conftest import NOW


def test_sends_auth_and_per_endpoint_version_headers(cal, cal_state):
    cal.event_types()
    cal.list_bookings()
    reqs = {r["path"]: r["headers"] for r in cal_state.requests}
    assert reqs["/v2/event-types"]["cal-api-version"] == "2026-06-12"
    assert reqs["/v2/bookings"]["cal-api-version"] == "2026-05-01"
    assert reqs["/v2/bookings"]["authorization"] == "Bearer cal_test_mock"


def test_event_types_normalized(cal):
    ets = cal.event_types()
    assert [e["id"] for e in ets] == [1001, 1002] and ets[0]["length_minutes"] == 30


def test_bad_key_is_auth_failed_not_retried(settings, mock_app):
    settings.cal_api_key = "nope"
    c = CalComClient(settings, http=TestClient(mock_app, base_url="http://mock"), sleep=lambda s: None)
    with pytest.raises(CalComError) as e:
        c.event_types()
    assert e.value.code == "auth_failed" and not e.value.retryable
    assert len([r for r in mock_app.state.cal.requests]) == 1


def test_reads_retry_on_503_then_succeed(cal, cal_state):
    cal_state.faults.append({"match": "GET /v2/event-types", "status": 503, "times": 2})
    assert len(cal.event_types()) == 2
    assert len(cal_state.requests) == 3


def test_reads_give_up_after_max_attempts(cal, cal_state):
    cal_state.faults.append({"match": "GET /v2/event-types", "status": 503, "times": 9})
    with pytest.raises(CalComError) as e:
        cal.event_types()
    assert e.value.code == "calcom_unavailable" and e.value.retryable
    assert len(cal_state.requests) == 3


def test_rate_limit_honours_retry_after(settings, mock_app):
    slept = []
    mock_app.state.cal.faults.append({"match": "GET /v2/event-types", "status": 429, "times": 1,
                                      "headers": {"retry-after": "2"}})
    c = CalComClient(settings, http=TestClient(mock_app, base_url="http://mock"), sleep=slept.append)
    assert c.event_types()
    assert slept == [2.0]


def test_writes_never_retry(cal, cal_state):
    cal_state.faults.append({"match": "POST /v2/bookings", "status": 503, "times": 1})
    from datetime import timedelta
    with pytest.raises(CalComError):
        cal.create_booking(1001, NOW + timedelta(days=3), "Peter Parker", "peter@example.com", "America/New_York")
    assert len([r for r in cal_state.requests if r["method"] == "POST"]) == 1


def test_write_timeout_is_unknown_outcome(settings):
    def boom(request):
        raise httpx.ReadTimeout("slow", request=request)
    c = CalComClient(settings, http=httpx.Client(transport=httpx.MockTransport(boom), base_url="http://x"),
                     sleep=lambda s: None)
    with pytest.raises(CalComError) as e:
        c.cancel_booking("bk_1")
    assert e.value.outcome_unknown and e.value.code == "timeout"


def test_read_timeout_retries_and_is_not_unknown(settings):
    n = {"c": 0}
    def boom(request):
        n["c"] += 1
        raise httpx.ConnectTimeout("slow", request=request)
    c = CalComClient(settings, http=httpx.Client(transport=httpx.MockTransport(boom), base_url="http://x"),
                     sleep=lambda s: None)
    with pytest.raises(CalComError) as e:
        c.event_types()
    assert n["c"] == 3 and not e.value.outcome_unknown


def test_pagination_follows_cursor(settings):
    app = create_app(now=lambda: NOW)
    st = app.state.cal
    from datetime import timedelta
    for i in range(5):
        st.add_booking(f"extra{i}", NOW + timedelta(days=10, hours=i), 30, 1001, "Peter Parker", f"peter{i}@example.com")
    c = CalComClient(settings, http=TestClient(app, base_url="http://mock"), sleep=lambda s: None)
    items, truncated = c.list_bookings(status="upcoming", max_items=100)
    assert len(items) == 8 and not truncated
    items, truncated = c.list_bookings(status="upcoming", max_items=3)
    assert len(items) == 3 and truncated


def test_pagination_cursor_followed_across_pages(settings):
    app = create_app(now=lambda: NOW)
    c = CalComClient(settings, http=TestClient(app, base_url="http://mock"), sleep=lambda s: None)
    items, truncated = c.list_bookings(status="upcoming", page_size=2)
    assert len(items) == 3 and not truncated
    assert len([r for r in app.state.cal.requests if r["path"] == "/v2/bookings"]) == 2
