"""python -m scheduler web [--mock] | cli [--mock]"""
from __future__ import annotations

import argparse
import sys
import threading
import time

import uvicorn

from .agent import Agent
from .calcom import CalComClient
from .config import Settings
from .llm import AnthropicLLM
from .session import Session
from .tools import Toolbox


def _start_mock(settings: Settings) -> None:
    from mock_calcom.app import MOCK_KEY, create_app
    cfg = uvicorn.Config(create_app(), host="127.0.0.1", port=8001, log_level="error")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    settings.cal_api_base = "http://127.0.0.1:8001"
    settings.cal_api_key = MOCK_KEY
    print("Using the built-in mock cal.com (seeded demo bookings, nothing real is touched).", file=sys.stderr)


def _check(settings: Settings, mock: bool) -> None:
    missing = []
    if not settings.anthropic_api_key:
        missing.append("ANTHROPIC_API_KEY")
    if not mock and not settings.cal_api_key:
        missing.append("CAL_API_KEY (or run with --mock)")
    if missing:
        sys.exit("Missing in .env / environment: " + ", ".join(missing) + "\nSee .env.example.")


def main() -> None:
    ap = argparse.ArgumentParser(prog="scheduler")
    ap.add_argument("mode", choices=["web", "cli"])
    ap.add_argument("--mock", action="store_true", help="use the bundled fake cal.com instead of the real API")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    settings = Settings.from_env()
    _check(settings, args.mock)
    if args.mock:
        _start_mock(settings)
    llm = AnthropicLLM(settings.anthropic_api_key, settings.model)

    if args.mode == "web":
        from .server import create_app
        uvicorn.run(create_app(settings, llm), host="127.0.0.1", port=args.port, log_level="warning")
        return

    agent = Agent(llm, Toolbox(CalComClient(settings)), settings)
    s = Session(tz_name=settings.user_timezone)
    print(f"Scheduling assistant ({s.tz_name}). Type 'quit' to exit.\n")
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if text.lower() in ("quit", "exit"):
            return
        if text:
            r = agent.chat(s, text)
            for ev in r.tool_events:
                print(f"  [{ev['tool']}{'' if ev['ok'] else ' FAILED: ' + str(ev['error'])}]")
            print(f"bot> {r.reply}\n")


if __name__ == "__main__":
    main()
