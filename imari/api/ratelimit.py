"""
Rate limiting: each caller gets N requests per minute (sliding window).      (OWASP API4)
Also used on the login endpoint, per client address, to slow down password guessing.

In memory: right for one API process. With several processes or servers behind a load
balancer, the counters must live in a shared store (e.g. Redis) instead.
"""
from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    def __init__(self, per_minute: int, window_seconds: float = 60.0):
        self.per_minute = per_minute
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, int]:
        """(allowed, seconds to wait before retrying)."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - self.window:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False, max(1, int(hits[0] + self.window - now) + 1)
            hits.append(now)
            return True, 0
