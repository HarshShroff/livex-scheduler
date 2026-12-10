"""In-memory stand-in for the parts of cal.com API v2 the assistant uses.

Follows the shapes and rules from the public v2 docs: Bearer auth, a required
`cal-api-version` header, slots grouped by local date (format=range), cursor
pagination, 4xx on unavailable times. Used by the tests (via TestClient) and
as `python -m mock_calcom` for running the app without a cal.com account.

Not a faithful re-implementation: one host, Mon-Fri 09:00-17:00 in HOST_TZ,
30-minute slot grid, 2h minimum notice.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

UTC = timezone.utc
HOST_TZ = "America/New_York"
MOCK_KEY = "cal_test_mock"
VERSIONS = {  # what each endpoint family demands, per the docs
    "event-types": "2026-06-12",
    "slots": "2024-09-04",
    "bookings-read": "2026-05-01",
    "bookings-write": "2026-02-25",
}
EVENT_TYPES = [
    {"id": 1001, "title": "30 Min Intro", "slug": "30min", "lengthInMinutes": 30, "hidden": False},
    {"id": 1002, "title": "60 Min Working Session", "slug": "60min", "lengthInMinutes": 60, "hidden": False},
]


def _iso(dt: datetime, tz: ZoneInfo | None = None) -> str:
    if tz is None:
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    d = dt.astimezone(tz)
    z = d.strftime("%z")
    return d.strftime("%Y-%m-%dT%H:%M:%S.000") + z[:3] + ":" + z[3:]


def _parse(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(UTC)


class State:
    def __init__(self, now: Callable[[], datetime], key: str = MOCK_KEY):
        self.now = now
        self.key = key
        self.bookings: dict[str, dict] = {}
        self.faults: list[dict] = []   # {"match": "POST /v2/bookings", "status": 503, "times": 1, "headers": {}}
        self.requests: list[dict] = []
        self._next_id = 5000

    def seed(self) -> None:
        tz = ZoneInfo(HOST_TZ)
        day = self.now().astimezone(tz).date()

        def nxt(d, n):
            while n:
                d += timedelta(days=1)
                if d.weekday() < 5:
                    n -= 1
            return d

        d1, d2 = nxt(day, 1), nxt(day, 2)
        self.add_booking("Roadmap sync", datetime.combine(d1, time(15, 0), tz), 30, 1001, "Tony Stark", "tony@stark.com")
        self.add_booking("Investor catch-up", datetime.combine(d1, time(11, 0), tz), 60, 1002, "Thanos", "thanos@universe.com")
        self.add_booking("Design review", datetime.combine(d2, time(10, 0), tz), 30, 1001, "Steve Rogers", "steve@example.com")

    def add_booking(self, title, start, minutes, et_id, name, email, tz_name=HOST_TZ) -> dict:
        self._next_id += 1
        uid = f"bk_{uuid.uuid4().hex[:10]}"
        start = start.astimezone(UTC)
        b = {
            "id": self._next_id, "uid": uid, "title": title, "description": "", "status": "accepted",
            "start": start, "end": start + timedelta(minutes=minutes), "duration": minutes,
            "eventTypeId": et_id, "attendees": [{"name": name, "email": email, "timeZone": tz_name}],
            "location": "https://app.cal.com/video/" + uid, "createdAt": self.now(),
        }
        self.bookings[uid] = b
        return b

    def is_free(self, start: datetime, minutes: int, exclude: str | None = None) -> bool:
        end = start + timedelta(minutes=minutes)
        if start < self.now() + timedelta(hours=2):
            return False
        tz = ZoneInfo(HOST_TZ)
        ls, le = start.astimezone(tz), end.astimezone(tz)
        if ls.weekday() >= 5 or ls.date() != le.date() or ls.time() < time(9) or le.time() > time(17):
            return False
        if ls.minute % 30 or ls.second:
            return False
        for b in self.bookings.values():
            if b["status"] != "accepted" or b["uid"] == exclude:
                continue
            if start < b["end"] and b["start"] < end:
                return False
        return True

    def out(self, b: dict) -> dict:
        d = dict(b)
        d["start"], d["end"] = _iso(b["start"]), _iso(b["end"])
        d["createdAt"] = d["updatedAt"] = _iso(b["createdAt"])
        et = next((e for e in EVENT_TYPES if e["id"] == b["eventTypeId"]), None)
        d["eventType"] = {"id": b["eventTypeId"], "slug": et["slug"] if et else ""}
        d["hosts"] = [{"id": 1, "name": "Nick Fury", "email": "nick.fury@example.com", "username": "nickfury",
                       "timeZone": HOST_TZ}]
        d["attendees"] = [{**a, "displayEmail": a["email"], "absent": False} for a in b["attendees"]]
        return d


def _err(status: int, message: str, code: str = "BadRequestException", headers: dict | None = None):
    return JSONResponse({"status": "error", "timestamp": "mock", "path": "mock",
                         "error": {"code": code, "message": message}}, status_code=status, headers=headers)


def create_app(now: Callable[[], datetime] | None = None, seed: bool = True, key: str = MOCK_KEY) -> FastAPI:
    app = FastAPI(title="mock cal.com v2")
    st = State(now or (lambda: datetime.now(UTC)), key)
    if seed:
        st.seed()
    app.state.cal = st

    @app.middleware("http")
    async def gate(request: Request, call_next):
        body = None
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = None
        st.requests.append({"method": request.method, "path": request.url.path,
                            "params": dict(request.query_params), "body": body,
                            "headers": {k: v for k, v in request.headers.items()
                                        if k in ("authorization", "cal-api-version")}})
        label = f"{request.method} {request.url.path}"
        for f in st.faults:
            if label.startswith(f["match"]) and f["times"] > 0:
                f["times"] -= 1
                if f.get("hang"):
                    await asyncio.sleep(f["hang"])
                return _err(f["status"], f.get("message", "injected fault"), "InjectedFault", f.get("headers"))
        if request.headers.get("authorization") != f"Bearer {st.key}":
            return _err(401, "Invalid API key", "UnauthorizedException")
        return await call_next(request)

    def need_version(request: Request, kind: str):
        if request.headers.get("cal-api-version") != VERSIONS[kind]:
            return _err(400, f"Invalid or missing cal-api-version header, expected {VERSIONS[kind]}")
        return None

    @app.get("/v2/event-types")
    async def event_types(request: Request):
        if (e := need_version(request, "event-types")):
            return e
        return {"status": "success", "data": EVENT_TYPES}

    @app.get("/v2/slots")
    async def slots(request: Request):
        if (e := need_version(request, "slots")):
            return e
        q = request.query_params
        et = next((x for x in EVENT_TYPES if str(x["id"]) == q.get("eventTypeId")), None)
        if et is None:
            return _err(404, "Event type not found", "NotFoundException")
        try:
            start, end = _parse(q["start"]), _parse(q["end"])
            tz = ZoneInfo(q.get("timeZone", "UTC"))
        except Exception:
            return _err(400, "start and end must be UTC ISO 8601 date strings and timeZone a valid IANA name")
        if end <= start:
            return _err(400, "end must be after start")
        if end - start > timedelta(days=31):
            return _err(400, "Date range too large (max 31 days)")
        minutes = int(q.get("duration") or et["lengthInMinutes"])
        exclude = q.get("bookingUidToReschedule")
        out: dict[str, list] = {}
        cur = start.replace(minute=(start.minute // 30) * 30, second=0, microsecond=0)
        while cur < end:
            if cur >= start and st.is_free(cur, minutes, exclude):
                out.setdefault(cur.astimezone(tz).strftime("%Y-%m-%d"), []).append(
                    {"start": _iso(cur, tz), "end": _iso(cur + timedelta(minutes=minutes), tz)})
            cur += timedelta(minutes=30)
        return {"status": "success", "data": out}

    @app.get("/v2/bookings")
    async def list_bookings(request: Request):
        if (e := need_version(request, "bookings-read")):
            return e
        q = request.query_params
        now_ = st.now()
        items = list(st.bookings.values())
        status = q.get("status")
        if status == "upcoming":
            items = [b for b in items if b["status"] == "accepted" and b["end"] > now_]
        elif status == "past":
            items = [b for b in items if b["status"] == "accepted" and b["end"] <= now_]
        elif status == "cancelled":
            items = [b for b in items if b["status"] == "cancelled"]
        elif status:
            return _err(400, f"Invalid status '{status}'")
        try:
            if q.get("afterStart"):
                a = _parse(q["afterStart"])
                items = [b for b in items if b["start"] >= a]
            if q.get("beforeEnd"):
                z = _parse(q["beforeEnd"])
                items = [b for b in items if b["end"] <= z]
        except ValueError:
            return _err(400, "afterStart/beforeEnd must be ISO 8601 with a timezone")
        if q.get("bookingUid"):
            items = [b for b in items if b["uid"] == q["bookingUid"]]
        if q.get("attendeeEmail"):
            items = [b for b in items if any(a["email"] == q["attendeeEmail"] for a in b["attendees"])]
        items.sort(key=lambda b: b["start"], reverse=q.get("sortStart") == "desc")
        limit = int(q.get("limit", 100))
        off = int(q.get("cursor", 0) or 0)
        page = items[off:off + limit]
        more = off + limit < len(items)
        return {"status": "success", "data": [st.out(b) for b in page],
                "pagination": {"nextCursor": str(off + limit) if more else None, "hasMore": more}}

    @app.post("/v2/bookings")
    async def create(request: Request):
        if (e := need_version(request, "bookings-write")):
            return e
        body = await request.json()
        att = body.get("attendee") or {}
        if not body.get("start") or not att.get("name") or not att.get("timeZone"):
            return _err(400, "start, attendee.name and attendee.timeZone are required")
        et = next((x for x in EVENT_TYPES if x["id"] == body.get("eventTypeId")), None)
        if not et:
            return _err(404, "Event type not found", "NotFoundException")
        try:
            start = _parse(body["start"])
        except ValueError:
            return _err(400, "start must be ISO 8601 in UTC")
        minutes = body.get("lengthInMinutes") or et["lengthInMinutes"]
        if start < st.now():
            return _err(400, "Attempting to book a meeting in the past.")
        if not st.is_free(start, minutes):
            return _err(400, "User either already has booking at this time or is not available")
        b = st.add_booking(et["title"], start, minutes, et["id"], att["name"], att.get("email", ""), att["timeZone"])
        return JSONResponse({"status": "success", "data": st.out(b)}, status_code=201)

    @app.post("/v2/bookings/{uid}/reschedule")
    async def reschedule(uid: str, request: Request):
        if (e := need_version(request, "bookings-write")):
            return e
        body = await request.json()
        old = st.bookings.get(uid)
        if not old:
            return _err(404, f"Booking with uid={uid} was not found", "NotFoundException")
        if old["status"] != "accepted":
            return _err(400, "Cannot reschedule a booking that is not active")
        try:
            start = _parse(body["start"])
        except Exception:
            return _err(400, "start must be ISO 8601 in UTC")
        if not st.is_free(start, old["duration"], exclude=uid):
            return _err(400, "User either already has booking at this time or is not available")
        a = old["attendees"][0]
        new = st.add_booking(old["title"], start, old["duration"], old["eventTypeId"], a["name"], a["email"], a["timeZone"])
        new["rescheduledFromUid"] = uid
        old["status"], old["rescheduledToUid"] = "cancelled", new["uid"]
        old["cancellationReason"] = body.get("reschedulingReason") or "Rescheduled"
        return {"status": "success", "data": st.out(new)}

    @app.post("/v2/bookings/{uid}/cancel")
    async def cancel(uid: str, request: Request):
        if (e := need_version(request, "bookings-write")):
            return e
        body = await request.json()
        b = st.bookings.get(uid)
        if not b:
            return _err(404, f"Booking with uid={uid} was not found", "NotFoundException")
        if b["status"] == "cancelled":
            return _err(400, "Cannot cancel a booking that is already cancelled")
        b["status"], b["cancellationReason"] = "cancelled", (body or {}).get("cancellationReason")
        return {"status": "success", "data": st.out(b)}

    return app
