"""限流器：单进程窗口用于本地模式，Redis 脚本用于多实例共享计数。"""

from __future__ import annotations

import math
import time
import uuid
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


class RedisSlidingWindowLimiter:
    """用 Redis 有序集合做原子滑动窗口，多个 API 实例共享同一计数。"""

    _SCRIPT = """
    local key = KEYS[1]
    local now = tonumber(ARGV[1])
    local window = tonumber(ARGV[2])
    local limit = tonumber(ARGV[3])
    local member = ARGV[4]
    redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
    local count = redis.call('ZCARD', key)
    if count >= limit then
      local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
      local wait = window - (now - tonumber(oldest[2] or now))
      return {0, math.ceil(wait)}
    end
    redis.call('ZADD', key, now, member)
    redis.call('EXPIRE', key, window)
    return {1, 0}
    """

    def __init__(self, client, limit: int, window_seconds: int, prefix: str = "agi:rate:") -> None:
        """保存 Redis 客户端和窗口参数；启动时 ping 失败由工厂回退。"""
        self.client = client
        self.limit = limit
        self.window_seconds = window_seconds
        self.prefix = prefix

    def allow(self, key: str) -> tuple[bool, int]:
        """原子地清理过期成员、判断额度并写入本次请求。"""
        result = self.client.eval(
            self._SCRIPT, 1, f"{self.prefix}{key}",
            time.time(), self.window_seconds, self.limit, f"{time.time()}:{uuid.uuid4().hex}",
        )
        allowed, wait = int(result[0]), int(result[1])
        return bool(allowed), max(0, wait)


def build_rate_limiter(settings, limit: int, window_seconds: int):
    """优先使用已配置的 Redis；连接失败时明确回退到进程内限流。"""
    redis_cfg = getattr(settings, "redis", None)
    if redis_cfg is not None:
        enabled = bool(getattr(redis_cfg, "enabled", False))
        url = str(getattr(redis_cfg, "url", "") or "")
        if enabled and url:
            try:
                from redis import Redis
                client = Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
                client.ping()
                return RedisSlidingWindowLimiter(client, limit, window_seconds)
            except Exception:
                import logging
                logging.getLogger(__name__).warning("Redis 限流不可用，回退到进程内限流")
    return SlidingWindowLimiter(limit, window_seconds)
