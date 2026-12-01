"""链路追踪上下文：把 request_id、run_id、node_id 绑定到日志与指标。"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

from app.core.metrics import METRICS


logger = logging.getLogger(__name__)
_trace: ContextVar[dict[str, str]] = ContextVar("agi_trace", default={})
_TRACE_KEYS = ("request_id", "run_id", "user_id", "node_id", "tool_name")


def bind_trace(**fields: str) -> Token:
    """在当前协程上下文合并追踪字段，返回可用于恢复的令牌。"""
    current = dict(_trace.get())
    for key, value in fields.items():
        if key in _TRACE_KEYS and value not in (None, ""):
            current[key] = str(value)
    return _trace.set(current)


def reset_trace(token: Token) -> None:
    """恢复绑定前的追踪上下文。"""
    _trace.reset(token)


def trace_fields() -> dict[str, str]:
    """返回当前追踪字段副本。"""
    return dict(_trace.get())


def log_event(event: str, level: int = logging.INFO, **fields) -> None:
    """输出带追踪字段的结构化 JSON 日志，默认不记录用户原文。"""
    payload = {"event": event}
    payload.update(trace_fields())
    payload.update({key: value for key, value in fields.items() if value is not None})
    logger.log(level, json.dumps(payload, ensure_ascii=False, default=str))


@contextmanager
def span(name: str, **labels: str) -> Iterator[dict]:
    """记录一段逻辑的耗时，写入指标并输出一条结束日志。"""
    started = time.perf_counter()
    try:
        yield {}
    finally:
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        METRICS.observe(f"agi_{name}_duration_ms", duration_ms)
        log_event("span.end", span=name, duration_ms=duration_ms, **labels)
