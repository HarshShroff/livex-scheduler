from fastapi.testclient import TestClient

from scheduler.server import create_app
from tests.conftest import NOW, FakeLLM, call, text


def client(settings, mock_app, steps):
    http = TestClient(mock_app, base_url="http://mock")
    app = create_app(settings, FakeLLM(steps), http=http, clock=lambda: NOW)
    return TestClient(app)


def test_chat_roundtrip_and_session_reuse(settings, mock_app):
    c = client(settings, mock_app, [call("list_bookings", start="2026-12-11", end="2026-12-11"),
                                    text("Two meetings tomorrow."), text("Anything else?")])
    r = c.post("/api/chat", json={"message": "what's tomorrow look like?"}).json()
    assert r["reply"] == "Two meetings tomorrow." and r["tool_events"][0]["tool"] == "list_bookings"
    sid = r["session_id"]
    r2 = c.post("/api/chat", json={"message": "thanks", "session_id": sid}).json()
    assert r2["session_id"] == sid


def test_validation(settings, mock_app):
    c = client(settings, mock_app, [])
    assert c.post("/api/chat", json={"message": ""}).status_code == 422
    assert c.post("/api/chat", json={"message": "   "}).status_code == 422
    assert c.post("/api/chat", json={"message": "x" * 2001}).status_code == 422
    assert c.post("/api/chat", json={}).status_code == 422


def test_unknown_session_id_starts_fresh(settings, mock_app):
    c = client(settings, mock_app, [text("hi")])
    r = c.post("/api/chat", json={"message": "hello", "session_id": "stale-from-before-restart"}).json()
    assert r["reply"] == "hi" and r["session_id"] != "stale-from-before-restart"


def test_bookings_sidebar_and_reset(settings, mock_app):
    c = client(settings, mock_app, [])
    j = c.get("/api/bookings").json()
    assert [b["title"] for b in j["bookings"]] == ["Investor catch-up", "Roadmap sync", "Design review"]
    assert j["bookings"][0]["when"] == "Fri Dec 11, 11:00 AM EST"
    assert j["bookings"][0]["location"].startswith("https://app.cal.com/video/")
    assert c.post("/api/reset", json={"session_id": "x"}).json() == {"ok": True}


def test_sidebar_reports_calcom_outage_as_502(settings, mock_app):
    mock_app.state.cal.faults.append({"match": "GET /v2/bookings", "status": 503, "times": 9})
    c = client(settings, mock_app, [])
    assert c.get("/api/bookings").status_code == 502


def test_index_served(settings, mock_app):
    c = client(settings, mock_app, [])
    r = c.get("/")
    assert r.status_code == 200 and "Scheduling assistant" in r.text and "Join meeting" in r.text
    assert c.get("/api/health").json()["ok"]
