"""Drive a running instance through /api/chat like the web UI does.

  python -m scheduler web --mock &      # real Claude + the bundled mock cal.com
  python scripts/smoke.py [--port 8000] "message 1" "message 2" ...
Prints each reply and the tool calls the assistant made.
"""
import argparse
import json
import sys
import urllib.request


def post(port, body):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=120))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("messages", nargs="+")
    a = ap.parse_args()
    sid = None
    for m in a.messages:
        r = post(a.port, {"message": m, "session_id": sid})
        sid = r["session_id"]
        print(f"\nyou> {m}")
        for e in r["tool_events"]:
            print(f"  [tool] {e['tool']} {e['input']} -> {'ok' if e['ok'] else 'ERROR ' + str(e['error'])}")
        print(f"bot> {r['reply']}")


if __name__ == "__main__":
    sys.exit(main())
