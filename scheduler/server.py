"""FastAPI app: JSON chat endpoint + the single-page web UI."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .agent import Agent
from .calcom import CalComClient, CalComError
from .config import Settings
from .llm import LLM
from .session import Session
from .timeutil import get_zone, human, TimeError
from .tools import Toolbox

STATIC = Path(__file__).parent / "static"
MAX_SESSIONS = 200
UTC = timezone.utc


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


class ResetIn(BaseModel):
    session_id: str


def create_app(settings: Settings, llm: LLM, http: httpx.Client | None = None,
               clock: Callable[[], datetime] | None = None) -> FastAPI:
    clock = clock or (lambda: datetime.now(UTC))
    cal = CalComClient(settings, http=http)
    tools = Toolbox(cal, clock)
    agent = Agent(llm, tools, settings, clock)
    sessions: dict[str, tuple[float, Session]] = {}
    get_zone(settings.user_timezone)  # fail at startup, not on the first message

    def get_session(sid: str | None) -> Session:
        if sid and sid in sessions:
            s = sessions[sid][1]
        else:
            s = Session(tz_name=settings.user_timezone)
            if len(sessions) >= MAX_SESSIONS:  # evict the least recently used
                sessions.pop(min(sessions, key=lambda k: sessions[k][0]))
        sessions[s.id] = (time.monotonic(), s)
        return s

    app = FastAPI(title="Scheduling assistant")

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.post("/api/chat")
    def chat(body: ChatIn):
        if not body.message.strip():
            raise HTTPException(422, "Message is empty.")
        s = get_session(body.session_id)
        with s.lock:  # one turn at a time per conversation
            r = agent.chat(s, body.message.strip())
        return {"session_id": s.id, "reply": r.reply, "tool_events": r.tool_events, "timezone": s.tz_name}

    @app.post("/api/reset")
    def reset(body: ResetIn):
        sessions.pop(body.session_id, None)
        return {"ok": True}

    @app.get("/api/bookings")
    def bookings(session_id: str | None = None):
        """Upcoming bookings for the sidebar (display only; the chat does all the changing)."""
        tz = (sessions[session_id][1].tz if session_id in sessions else get_zone(settings.user_timezone))
        try:
            items, _ = cal.list_bookings(status="upcoming", after_start=clock(), max_items=20)
        except CalComError as e:
            raise HTTPException(502, e.message)
        return {"timezone": tz.key, "bookings": [
            {"title": b["title"], "when": human(b["start"], tz),
             "with": ", ".join(a["name"] for a in b["attendees"]), "location": b.get("location")} for b in items]}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
