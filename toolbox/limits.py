"""单进程、线程安全的限流与上海自然日配额。"""

import math
import time
from datetime import datetime, timedelta, timezone
from threading import Lock

SHANGHAI = timezone(timedelta(hours=8))


class RateLimiter:
    def __init__(self, rate_per_min: float, burst: int, clock=time.monotonic):
        if not math.isfinite(rate_per_min) or rate_per_min <= 0 or burst < 1:
            raise ValueError("rate_per_min 必须大于 0，burst 至少为 1")
        self.rate = rate_per_min / 60
        self.burst = burst
        self.clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = Lock()
        self._last_cleanup = clock()

    def allow(self, key: str) -> bool:
        with self._lock:
            now = self.clock()
            if now - self._last_cleanup >= 60:
                idle = self.burst / self.rate
                self._buckets = {
                    k: v for k, v in self._buckets.items() if now - v[1] < idle
                }
                self._last_cleanup = now
            tokens, last = self._buckets.get(key, (float(self.burst), now))
            tokens = min(self.burst, tokens + max(0, now - last) * self.rate)
            allowed = tokens >= 1
            self._buckets[key] = (tokens - 1 if allowed else tokens, now)
            return allowed


class DailyQuota:
    def __init__(self, limit: int, clock=time.time):
        if limit < 0:
            raise ValueError("每日配额不能为负数")
        self.limit = limit
        self.clock = clock
        self._day = None
        self._counts: dict[str, int] = {}
        self._lock = Lock()

    def consume(self, key: str) -> bool:
        with self._lock:
            day = datetime.fromtimestamp(self.clock(), SHANGHAI).date()
            if day != self._day:
                self._counts.clear()
                self._day = day
            used = self._counts.get(key, 0)
            if used >= self.limit:
                return False
            self._counts[key] = used + 1
            return True
