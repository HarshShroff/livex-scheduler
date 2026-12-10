from __future__ import annotations

from datetime import datetime, timezone
from itertools import count

import pytest
from fastapi.testclient import TestClient

from mock_calcom.app import MOCK_KEY, create_app as create_mock
from scheduler.calcom import CalComClient
from scheduler.config import Settings
from scheduler.llm import LLMReply
from scheduler.session import Session
from scheduler.tools import Toolbox

# Thu 2026-12-10 09:00 America/New_York (EST, UTC-5). Mock seed: Fri 12-11 11:00 (60m) + 15:00 (30m), Mon 12-14 10:00.
NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def settings():
    return Settings(cal_api_key=MOCK_KEY, cal_api_base="http://mock", anthropic_api_key="x",
                    user_timezone="America/New_York")


@pytest.fixture
def mock_app():
    return create_mock(now=lambda: NOW)


@pytest.fixture
def cal_state(mock_app):
    return mock_app.state.cal


@pytest.fixture
def cal(settings, mock_app):
    http = TestClient(mock_app, base_url="http://mock")
    return CalComClient(settings, http=http, sleep=lambda s: None)


@pytest.fixture
def toolbox(cal):
    return Toolbox(cal, clock=lambda: NOW)


@pytest.fixture
def session():
    return Session(tz_name="America/New_York")


def booking_uid(cal_state, title):
    return next(b["uid"] for b in cal_state.bookings.values() if b["title"] == title)


class FakeLLM:
    """Scripted model. Each step is a list of content blocks or a callable(messages)->list."""
    def __init__(self, steps):
        self.steps, self.calls, self._ids = list(steps), [], count(1)

    def complete(self, system, messages, tools):
        self.calls.append({"system": system, "n_messages": len(messages), "tools": len(tools)})
        step = self.steps.pop(0)
        blocks = step(messages) if callable(step) else step
        has_tool = any(b["type"] == "tool_use" for b in blocks)
        return LLMReply(content=blocks, stop_reason="tool_use" if has_tool else "end_turn")


def text(t):
    return [{"type": "text", "text": t}]


_ids = count(1)


def call(name, **inp):
    return [{"type": "tool_use", "id": f"toolu_{next(_ids)}", "name": name, "input": inp}]
