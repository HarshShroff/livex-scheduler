"""The conversation loop: user message -> (model <-> tools)* -> reply."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .config import Settings
from .llm import LLM
from .session import Session
from .timeutil import human
from .tools import TOOL_SPECS, Toolbox

log = logging.getLogger("scheduler.agent")
UTC = timezone.utc

SYSTEM_PROMPT = """You are the scheduling assistant for a busy founder who runs their day out of cal.com. \
They talk to you in plain language; you do the work with your tools. No forms, no menus.

How to work
- If the event type and exact start are known, preflight overlaps before asking for missing attendee name/email. If a conflict is reported, name it and ask whether to proceed while requesting any missing details in that same question. Only retry with confirmed=true after a clear yes in the next user message; never preflight using a guessed time.
- After booking or listing, include the meeting link or location when the tool provides one. Omit it when none is provided; never invent a location.
- If a tool reports overlap_confirmation_required, name the conflicting meeting and ask whether to proceed. Retry with confirmed=true only after a clear yes in the next user message.
- Availability comes from Cal.com. Don't guess why a time is unavailable (such as host timezone, working hours, buffers, or calendar blocks) unless a tool explicitly reports the reason. Say Cal.com did not return it as open and offer its alternatives.
- Facts come from tools, never from memory or guesses: availability, bookings, event types. Never invent an \
attendee email, a booking, or an open slot.
- To book you need: which event type, the attendee's name and real email, and a start time. Infer what you can \
(only one event type, or the user says "30-min" and one matches). Ask for what is missing in ONE short question. \
When the time is vague ("Thursday afternoon"), look up slots and offer 3 to 5 good options instead of asking \
the user to pick a time blind. Morning = 8-12, afternoon = 12-17, evening = 17-20 in the user's timezone.
- Once the user has given the details and a specific time, just book it. No extra "are you sure".
- Cancelling and rescheduling change something that already exists. Find the booking with list_bookings, tell the \
user exactly what will change (which meeting, who with, old and new time) and wait for their yes. Only after they \
say yes in a later message, call the tool with confirmed=true. If the tool answers confirmation_required, the user \
has not had a chance to answer yet: ask them and stop, do not retry in the same turn. For "move my 3pm to later \
today": find the 3pm booking, check slots later today (pass reschedule_booking_uid), propose or confirm the new time.
- If a tool returns an error, tell the user plainly what happened in one sentence and offer the next step \
(use the alternatives it returns). If a write returned outcome_unknown, check list_bookings before retrying.
- If several bookings match what the user described, list them and ask which one.
- If the user's timezone changes (travel), call set_timezone.

Style: short and direct, like a good chief of staff. Times like "Thu Dec 17, 3:00 PM EST". Plain text, a short \
list when listing several things, no tables, no headers. Do not show booking ids unless asked. Say what you did \
after you did it (what was booked, with whom, when). Do not add unrequested commentary or reminders of \
unrelated open items."""


@dataclass
class TurnResult:
    reply: str
    tool_events: list[dict] = field(default_factory=list)


def _summarize_args(args: dict) -> str:
    keep = {k: v for k, v in args.items() if k not in ("notes",)}
    s = json.dumps(keep, ensure_ascii=False)
    return s if len(s) <= 160 else s[:157] + "..."


class Agent:
    def __init__(self, llm: LLM, tools: Toolbox, settings: Settings,
                 clock: Callable[[], datetime] | None = None):
        self.llm, self.tools, self.settings = llm, tools, settings
        self.clock = clock or (lambda: datetime.now(UTC))

    def _system(self, s: Session) -> str:
        now = self.clock().astimezone(s.tz)
        return (SYSTEM_PROMPT + f"\n\nRight now it is {now:%A %Y-%m-%d %H:%M} ({s.tz_name}, UTC{now:%z}). "
                f"The user's timezone is {s.tz_name}; read and show all times in it unless told otherwise.")

    def chat(self, s: Session, user_text: str) -> TurnResult:
        s.user_turn += 1
        start_len = len(s.history)
        s.history.append({"role": "user", "content": user_text})
        events: list[dict] = []
        ran_tools = False
        try:
            for _ in range(self.settings.max_tool_rounds):
                reply = self.llm.complete(self._system(s), s.history, TOOL_SPECS)
                s.history.append({"role": "assistant", "content": reply.content})
                calls = [b for b in reply.content if b["type"] == "tool_use"]
                if not calls:
                    text = "\n".join(b["text"] for b in reply.content if b["type"] == "text").strip()
                    if reply.stop_reason == "max_tokens":
                        text += "\n\n(My answer was cut off. Ask me to continue.)"
                    s.trim(self.settings.max_history_messages)
                    return TurnResult(text or "Done.", events)
                results = []
                for c in calls:
                    out = self.tools.run(s, c["name"], c["input"])
                    ran_tools = True
                    events.append({"tool": c["name"], "input": _summarize_args(c["input"]), "ok": bool(out.get("ok")),
                                   "error": out.get("error")})
                    results.append({"type": "tool_result", "tool_use_id": c["id"],
                                    "content": json.dumps(out, ensure_ascii=False),
                                    **({} if out.get("ok") else {"is_error": True})})
                s.history.append({"role": "user", "content": results})
            # too many rounds: ask for a wrap-up instead of looping forever
            s.history[-1]["content"].append(
                {"type": "text", "text": "Stop calling tools now and tell me where things stand."})
            reply = self.llm.complete(self._system(s), s.history, TOOL_SPECS)
            s.history.append({"role": "assistant", "content": reply.content})
            text = "\n".join(b["text"] for b in reply.content if b["type"] == "text").strip()
            return TurnResult(text or "I got stuck on that one. Could you rephrase?", events)
        except Exception as e:  # LLM/network failure: keep the transcript valid, tell the user
            log.exception("turn failed")
            if not ran_tools:
                del s.history[start_len:]          # nothing happened yet; make the retry clean
            elif s.history and s.history[-1]["role"] == "assistant":
                pass                               # ends on an assistant turn: valid as is
            msg = ("I lost my connection to the language model, so I could not finish that. "
                   if "anthropic" in type(e).__module__ else "Something went wrong on my side. ")
            if ran_tools:
                msg += "Some steps already ran, so check your calendar before repeating the request."
            else:
                msg += "Nothing was changed. Please try again."
            return TurnResult(msg, events)
