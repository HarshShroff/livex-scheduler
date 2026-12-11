"""Per-conversation state. Kept in memory (see README for the tradeoff)."""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from .timeutil import get_zone


@dataclass
class Session:
    tz_name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    history: list[dict] = field(default_factory=list)   # Anthropic-format messages
    user_turn: int = 0
    # booking uid -> user turn on which the model last saw / was told about it (see Toolbox._confirm_gate)
    seen: dict[str, int] = field(default_factory=dict)
    # overlap action fingerprint -> user turn on which the warning was presented
    overlap_warnings: dict[str, int] = field(default_factory=dict)
    event_types: list[dict] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def tz(self) -> ZoneInfo:
        return get_zone(self.tz_name)

    def trim(self, max_messages: int) -> None:
        """Drop the oldest turns but only at a plain user-text boundary, so tool_use/tool_result pairs
        are never split (the API rejects orphaned tool results)."""
        if len(self.history) <= max_messages:
            return
        cut = len(self.history) - max_messages
        for i in range(cut, len(self.history)):
            m = self.history[i]
            if m["role"] == "user" and isinstance(m["content"], str):
                del self.history[:i]
                return
        # no safe boundary in the tail: keep everything rather than corrupt the transcript
