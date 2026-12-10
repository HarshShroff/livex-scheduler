"""Settings read from the environment (optionally a .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv(path: str | Path = ".env") -> None:
    """Tiny .env loader (KEY=VALUE lines). Existing environment variables win."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)


@dataclass
class Settings:
    cal_api_key: str = ""
    cal_api_base: str = "https://api.cal.com"
    anthropic_api_key: str = ""
    model: str = "claude-sonnet-5-5"
    user_timezone: str = "America/New_York"
    # cal-api-version headers are per endpoint family (from the v2 docs).
    v_bookings_write: str = "2026-02-25"
    v_bookings_read: str = "2026-05-01"
    v_slots: str = "2024-09-04"
    v_event_types: str = "2026-06-12"
    request_timeout: float = 20.0
    max_tool_rounds: int = 8
    max_history_messages: int = 40

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        g = os.environ.get
        d = cls()
        return cls(
            cal_api_key=g("CAL_API_KEY", ""),
            cal_api_base=g("CAL_API_BASE", d.cal_api_base).rstrip("/"),
            anthropic_api_key=g("ANTHROPIC_API_KEY", ""),
            model=g("CLAUDE_MODEL", d.model),
            user_timezone=g("USER_TIMEZONE", d.user_timezone),
            v_bookings_write=g("CAL_VERSION_BOOKINGS_WRITE", d.v_bookings_write),
            v_bookings_read=g("CAL_VERSION_BOOKINGS_READ", d.v_bookings_read),
            v_slots=g("CAL_VERSION_SLOTS", d.v_slots),
            v_event_types=g("CAL_VERSION_EVENT_TYPES", d.v_event_types),
        )
