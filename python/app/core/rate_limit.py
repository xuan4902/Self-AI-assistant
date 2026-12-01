"""单进程请求限流，用于本地部署的基础防护。"""

from __future__ import annotations

import math
import time
from collections import deque
from threading import Lock
from typing import Callable


class SlidingWindowLimiter:
    """按调用者维护固定时间窗内的请求时间。"""

    def __init__(self, limit: int, window_seconds: int, clock: Callable[[], float] = time.monotonic,
                 max_keys: int = 10000) -> None:
        """设置请求上限、窗口大小和可替换的时钟。"""
        if limit < 1 or window_seconds < 1 or max_keys < 1:
            raise ValueError("rate limit and window must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self.max_keys = max_keys
        self._calls: dict[str, deque[float]] = {}
        self._lock = Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """返回是否放行及需要等待的秒数。"""
        now = self.clock()
        with self._lock:
            if key not in self._calls:
                for old_key, history in list(self._calls.items()):
                    if not history or now - history[-1] >= self.window_seconds:
                        self._calls.pop(old_key, None)
                if len(self._calls) >= self.max_keys:
                    return False, self.window_seconds
            calls = self._calls.setdefault(key, deque())
            while calls and now - calls[0] >= self.window_seconds:
                calls.popleft()
            if len(calls) >= self.limit:
                return False, max(1, math.ceil(self.window_seconds - (now - calls[0])))
            calls.append(now)
            return True, 0
