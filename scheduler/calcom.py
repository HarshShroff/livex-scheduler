"""Thin, typed-ish client for the cal.com v2 REST API.

Only what the assistant needs: event types, slots, bookings (list/create/
reschedule/cancel). Reads retry on 429/5xx/timeouts; writes never retry
(a retried POST could double-book), a timed-out write is reported as an
"unknown outcome" so the caller can verify by listing bookings.
"""
from __future__ import annotations

import time as _time
from datetime import datetime
from typing import Any, Callable

import httpx

from .config import Settings
from .timeutil import parse_iso, utc_z


class CalComError(Exception):
    def __init__(self, message: str, status: int | None = None, code: str = "", retryable: bool = False,
                 outcome_unknown: bool = False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.retryable = retryable
        self.outcome_unknown = outcome_unknown

    def as_dict(self) -> dict:
        return {"ok": False, "error": self.code or "calcom_error", "message": self.message, "http_status": self.status,
                "retryable": self.retryable, "outcome_unknown": self.outcome_unknown}


def _error_from_response(r: httpx.Response) -> CalComError:
    code, msg = "", ""
    try:
        body = r.json()
    except ValueError:
        body = {}
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("statusCode") or "")
            m = err.get("message") or err.get("details")
            msg = m if isinstance(m, str) else str(m or "")
        elif isinstance(err, str):
            msg = err
        msg = msg or str(body.get("message") or "")
    msg = msg or (r.text or "")[:200] or f"HTTP {r.status_code}"
    s = r.status_code
    if s in (401, 403):
        code, msg = "auth_failed", f"cal.com rejected the API key ({s}). Check CAL_API_KEY. Detail: {msg}"
    elif s == 404:
        code = code or "not_found"
    elif s == 429:
        code = "rate_limited"
    elif s >= 500:
        code = "calcom_unavailable"
    elif not code:
        code = "bad_request"
    return CalComError(msg, status=s, code=code, retryable=s == 429 or s >= 500)


class CalComClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None,
                 sleep: Callable[[float], None] = _time.sleep, max_attempts: int = 3):
        self.s = settings
        self.http = http or httpx.Client(base_url=settings.cal_api_base, timeout=settings.request_timeout)
        self._sleep = sleep
        self.max_attempts = max_attempts

    # ---- low level -------------------------------------------------------
    def _headers(self, version: str) -> dict:
        return {"Authorization": f"Bearer {self.s.cal_api_key}", "cal-api-version": version,
                "Content-Type": "application/json"}

    def _request(self, method: str, path: str, version: str, *, params: dict | None = None,
                 json: dict | None = None, retry: bool) -> Any:
        attempts = self.max_attempts if retry else 1
        last: CalComError | None = None
        for i in range(attempts):
            try:
                r = self.http.request(method, path, headers=self._headers(version), params=params, json=json)
            except httpx.TimeoutException:
                last = CalComError("cal.com did not answer in time.", code="timeout", retryable=retry,
                                   outcome_unknown=not retry)
            except httpx.TransportError as e:
                last = CalComError(f"Could not reach cal.com ({type(e).__name__}).", code="network_error",
                                   retryable=retry, outcome_unknown=not retry)
            else:
                if r.status_code < 400:
                    try:
                        return r.json()
                    except ValueError:
                        raise CalComError("cal.com returned a non-JSON response.", status=r.status_code,
                                          code="bad_response", outcome_unknown=not retry)
                last = _error_from_response(r)
                if not (retry and last.retryable):
                    raise last
                if r.status_code == 429:
                    try:
                        self._sleep(min(float(r.headers.get("retry-after", "1")), 5.0))
                    except ValueError:
                        self._sleep(1.0)
                    continue
            if last is not None and not (retry and last.retryable):
                raise last
            if i < attempts - 1:
                self._sleep(0.5 * (2 ** i))
        assert last is not None
        raise last

    # ---- event types -----------------------------------------------------
    def event_types(self) -> list[dict]:
        body = self._request("GET", "/v2/event-types", self.s.v_event_types, retry=True)
        data = body.get("data", [])
        if isinstance(data, dict):  # older shape: {"eventTypeGroups": [{"eventTypes": [...]}]}
            groups = data.get("eventTypeGroups", [])
            data = [et for g in groups for et in g.get("eventTypes", [])]
        out = []
        for et in data:
            out.append({
                "id": et["id"],
                "title": et.get("title", ""),
                "slug": et.get("slug", ""),
                "length_minutes": et.get("lengthInMinutes") or et.get("length"),
                "length_options": et.get("lengthInMinutesOptions") or [],
                "hidden": bool(et.get("hidden", False)),
            })
        return out

    # ---- slots -----------------------------------------------------------
    def slots(self, event_type_id: int, start: datetime, end: datetime, tz_name: str,
              duration: int | None = None, reschedule_uid: str | None = None) -> list[dict]:
        """Available slots in [start, end). Returns [{'start': iso-utc, 'end': iso-utc|None}] sorted."""
        params: dict[str, Any] = {"eventTypeId": event_type_id, "start": utc_z(start), "end": utc_z(end),
                                  "timeZone": tz_name, "format": "range"}
        if duration:
            params["duration"] = duration
        if reschedule_uid:
            params["bookingUidToReschedule"] = reschedule_uid
        body = self._request("GET", "/v2/slots", self.s.v_slots, params=params, retry=True)
        data = body.get("data", {}) or {}
        out = []
        for _day, items in data.items():
            for it in items:
                st = it["start"] if isinstance(it, dict) else it
                en = it.get("end") if isinstance(it, dict) else None
                out.append({"start": utc_z(parse_iso(st)), "end": utc_z(parse_iso(en)) if en else None})
        out.sort(key=lambda s: s["start"])
        return out

    # ---- bookings --------------------------------------------------------
    def list_bookings(self, status: str | None = "upcoming", after_start: datetime | None = None,
                      before_end: datetime | None = None, attendee_email: str | None = None,
                      booking_uid: str | None = None, max_items: int = 100, page_size: int = 100) -> tuple[list[dict], bool]:
        """Returns (bookings sorted by start asc, truncated)."""
        params: dict[str, Any] = {"sortStart": "asc", "limit": min(page_size, 100)}
        if status:
            params["status"] = status
        if after_start:
            params["afterStart"] = utc_z(after_start)
        if before_end:
            params["beforeEnd"] = utc_z(before_end)
        if attendee_email:
            params["attendeeEmail"] = attendee_email
        if booking_uid:
            params["bookingUid"] = booking_uid
        items: list[dict] = []
        truncated = False
        for _page in range(10):
            body = self._request("GET", "/v2/bookings", self.s.v_bookings_read, params=params, retry=True)
            items.extend(body.get("data", []) or [])
            pg = body.get("pagination") or {}
            cursor = pg.get("nextCursor")
            if pg.get("hasMore") and cursor:
                if len(items) >= max_items:
                    truncated = True
                    break
                params["cursor"] = cursor
            else:
                break
        truncated = truncated or len(items) > max_items
        return [normalize_booking(b) for b in items[:max_items]], truncated

    def create_booking(self, event_type_id: int, start: datetime, name: str, email: str, tz_name: str,
                       length_minutes: int | None = None, notes: str | None = None,
                       guests: list[str] | None = None) -> dict:
        payload: dict[str, Any] = {"start": utc_z(start), "eventTypeId": event_type_id,
                                   "attendee": {"name": name, "email": email, "timeZone": tz_name, "language": "en"}}
        if length_minutes:
            payload["lengthInMinutes"] = length_minutes
        if notes:
            payload["bookingFieldsResponses"] = {"notes": notes}
        if guests:
            payload["guests"] = guests
        body = self._request("POST", "/v2/bookings", self.s.v_bookings_write, json=payload, retry=False)
        return normalize_booking(_first(body.get("data")))

    def reschedule_booking(self, uid: str, start: datetime, reason: str | None = None,
                           rescheduled_by: str | None = None) -> dict:
        payload: dict[str, Any] = {"start": utc_z(start)}
        if reason:
            payload["reschedulingReason"] = reason
        if rescheduled_by:
            payload["rescheduledBy"] = rescheduled_by
        body = self._request("POST", f"/v2/bookings/{uid}/reschedule", self.s.v_bookings_write, json=payload,
                             retry=False)
        return normalize_booking(_first(body.get("data")))

    def cancel_booking(self, uid: str, reason: str | None = None) -> dict:
        payload = {"cancellationReason": reason} if reason else {}
        body = self._request("POST", f"/v2/bookings/{uid}/cancel", self.s.v_bookings_write, json=payload,
                             retry=False)
        data = body.get("data")
        return normalize_booking(_first(data)) if data else {"uid": uid, "status": "cancelled"}


def _first(data: Any) -> dict:
    if isinstance(data, list):
        return data[0] if data else {}
    return data or {}


def normalize_booking(b: dict) -> dict:
    et = b.get("eventType") or {}
    return {
        "uid": b.get("uid"),
        "title": b.get("title"),
        "status": b.get("status"),
        "start": utc_z(parse_iso(b["start"])) if b.get("start") else None,
        "end": utc_z(parse_iso(b["end"])) if b.get("end") else None,
        "duration_minutes": b.get("duration"),
        "event_type_id": et.get("id") or b.get("eventTypeId"),
        "attendees": [{"name": a.get("name"), "email": a.get("email"), "timezone": a.get("timeZone")}
                      for a in b.get("attendees", []) or []],
        "location": b.get("location") or b.get("meetingUrl"),
        "rescheduled_from_uid": b.get("rescheduledFromUid"),
        "rescheduled_to_uid": b.get("rescheduledToUid"),
        "cancellation_reason": b.get("cancellationReason"),
    }
