# Scheduling assistant for cal.com

A chat assistant that runs a cal.com calendar in plain language. You type "book a 30-min intro with a candidate Thursday afternoon" or "move my 3pm to later today" and it checks availability, books, lists, reschedules and cancels through the cal.com v2 API. It has a small web UI and a terminal mode. Python 3.12, Claude for the language part.

## Run it

Built and tested on Python 3.12 (3.11 should work). Needs an Anthropic API key.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then fill in the keys
```

**API keys.** The chat needs an Anthropic API key (`ANTHROPIC_API_KEY` in `.env`). The language part only talks to Claude, through one small class in `scheduler/llm.py`. Running against your own cal.com account also needs a `CAL_API_KEY`. The mock mode doesn't.

**No key?** `pytest -q` needs no keys and no network, because it uses a scripted fake model and the bundled mock. The demo video shows the real model driving a real cal.com account.

**Without a cal.com account** (bundled mock, seeded with Roadmap sync with Tony Stark, Investor catch-up with Thanos, and Design review with Steve Rogers):

```bash
python -m scheduler web --mock        # http://127.0.0.1:8000
python -m scheduler cli --mock        # same thing in the terminal
```

`--mock` replaces Cal.com only. The running assistant still calls Anthropic, so `ANTHROPIC_API_KEY` is required. The test suite uses a scripted fake LLM and needs no API keys.

**Against your real cal.com account:**

1. In cal.com go to Settings > Security > API keys and create a key.
2. Put it in `.env` as `CAL_API_KEY`, along with `ANTHROPIC_API_KEY` and your `USER_TIMEZONE` (IANA name, e.g. `America/New_York`).
3. Make sure the account has at least one event type (a new account has "30 min").
4. `python -m scheduler web`

Only `.env.example` is committed. `.env` is git-ignored.

## Seed a live demo calendar

Set `DEMO_EMAIL` in `.env` to an inbox you control. The seed script creates a unique plus-address for each Marvel attendee, all delivered to that inbox; cleanup recognizes those same addresses. Preview first, then apply:

The first booking is planned for today; the remaining bookings are spaced across next Monday, subject to your Cal.com availability.

```bash
python scripts/seed_demo.py
python scripts/seed_demo.py --apply
python scripts/seed_demo.py --cleanup --apply
```

These are real bookings and send invitations. Use the same `DEMO_EMAIL` for cleanup.

## Tests

```bash
pytest -q
```

81 tests, about two seconds, no network and no API keys. They run against an in-repo mock of the cal.com v2 endpoints (`mock_calcom/`) and a scripted fake LLM. Covered: timezone and DST handling, availability, double booking, race conditions, idempotent retries, the confirmation rules for cancel/reschedule, API outages and timeouts, pagination, transcript validity after history trimming, and the HTTP endpoints.

`scripts/smoke.py` drives a running instance through the same `/api/chat` endpoint the UI uses, with the real model:

```bash
python -m scheduler web --mock &
python scripts/smoke.py "what's on my calendar tomorrow?" "book a 30-min intro Friday afternoon"
```

## How it works

```
browser / CLI -> FastAPI (/api/chat) -> Agent loop -> Claude (tool use)
                                            |
                                         Toolbox  -> CalComClient -> cal.com /v2
```

- `scheduler/agent.py`: the loop. User message goes in, Claude may call tools, results go back, repeat until it answers. Capped at 8 rounds.
- `scheduler/tools.py`: seven tools (`list_event_types`, `find_available_slots`, `list_bookings`, `create_booking`, `reschedule_booking`, `cancel_booking`, `set_timezone`). All the correctness rules live here.
- `scheduler/calcom.py`: a small client for event types, slots and bookings.
- `scheduler/timeutil.py`: local time in, UTC out.
- `scheduler/session.py`: per-conversation state (message history, timezone, which bookings were shown on which turn).

## Design decisions

**Rules live in code, not in the prompt.** The system prompt sets tone and workflow, but anything that must be true is enforced in the tool layer, where the model can't talk its way past it:

- Times are read in the user's timezone and sent to cal.com as UTC. Local times that don't exist (DST gap) or happen twice (fall back) are rejected with a message instead of guessed.
- Availability is re-checked right before a write. If the slot is gone, the tool returns the nearest open slots, so the user gets "3pm is taken, how about 3:30?" instead of a raw 400.
- Booking the same attendee at the same start twice is a no-op that reports the existing booking. A retry after a flaky response can't double book.
- Cancel and reschedule need a human turn between the assistant first seeing the booking and the write. `confirmed=true` is refused if the booking was surfaced in the current turn. One message, or text planted in a booking title, can't find and change a booking in a single step. Creating a booking doesn't need this: the user asked for it and supplied the details.
- Attendee emails are validated and never filled in by the model. If one is missing, the assistant asks.

**Failures are data for the model.** Tool errors come back as structured results (`slot_unavailable`, `auth_failed`, `calcom_unavailable`, `bad_time`, ...) marked `is_error`, so Claude can explain and recover. A bug inside a tool is caught and reported the same way, so the transcript never has a tool call without a result.

**Retries only where they're safe.** Reads retry on 429, 5xx and timeouts (honouring `Retry-After`). Writes never retry. A write that times out is reported as outcome unknown, and the assistant is told to check the bookings list before trying again.

**Slots are returned compactly.** Grouped by day with explicit offsets, capped per day and in total (and flagged when thinned), to keep tool results small. If a range has nothing open, the result includes the next open slots over the following two weeks.

**API version headers.** cal.com v2 wants a `cal-api-version` header that differs per endpoint. The defaults follow the current docs and are overridable in `.env` if the API rejects one.

## Tradeoffs and limits

- **In-memory sessions.** A server restart drops conversations (the browser then starts a fresh one). Fine for one user; a real deployment would put sessions in Redis or a database.
- **Single user, single account.** The API key acts as the host. There is no login, so don't expose the server publicly. It binds to localhost.
- **No streaming.** The UI waits for the full reply and shows the tool calls that ran. Streaming would feel faster.
- **Mock is not cal.com.** The mock follows the documented request and response shapes, with one host, weekday 9-5 hours and a 30-minute grid. Real accounts have richer rules (buffers, notice periods, seats, team events, required booking fields). Custom booking fields beyond a notes field are not handled.
- **No recurring, seated or team events.** Only individual event types.
- **Language understanding is Claude's.** Phrases like "Thursday afternoon" become a concrete range inside the model, anchored by the current date and timezone injected into the prompt. The tests script the model, so they check the plumbing, not the language understanding. That part I checked by hand with the real model.

## What I'd do next

- Stream replies and show proposed slots as clickable chips.
- Persist sessions and add auth, then deploy it behind a login.
- Run an eval set of real phrasings ("push my 3pm back an hour", "anything with Tony next week") against the real model and track pass rate when the prompt or model changes.
- Support team and recurring event types and required booking fields.
- Proactive help: flag conflicts, suggest reschedules when someone cancels.

## Layout

```
scheduler/      app code (agent, tools, cal.com client, server, static UI)
mock_calcom/    in-memory cal.com v2 stand-in (tests and --mock)
tests/          pytest suite
scripts/        smoke.py
```
