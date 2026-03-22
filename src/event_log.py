from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from typing import Deque


class EventLog:
    def __init__(self, maxlen: int = 100):
        self._entries: Deque[dict] = deque(maxlen=maxlen)

    def add(self, event: str, message: str, level: str = "info") -> None:
        self._entries.appendleft({
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "event": event,
            "message": message,
            "level": level,
        })

    def entries(self) -> list[dict]:
        return list(self._entries)


event_log = EventLog()
