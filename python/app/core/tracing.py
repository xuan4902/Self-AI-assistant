"""链路追踪上下文：把 request_id、run_id、node_id 绑定到日志与指标。"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

from opentelemetry import trace as otel_trace

from app.core.metrics import METRICS

logger = logging.getLogger(__name__)
_tracer = otel_trace.get_tracer("agi-saber")
_configured = False


def configure_tracing() -> bool:
    """配置 OTLP 导出；未设置 endpoint 时保持 no-op，避免误报“已上报”。"""
    global _configured
    if _configured or not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return _configured
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": "agi-saber"}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        otel_trace.set_tracer_provider(provider)
        _configured = True
        return True
    except Exception:
        logger.warning("OpenTelemetry exporter 初始化失败，继续使用本地 span", exc_info=True)
        return False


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


def log_event(event: str, level: int = logging.INFO, /, **fields: object) -> None:
    """输出带追踪字段的结构化 JSON 日志，默认不记录用户原文。"""
    payload: dict[str, object] = {"event": event}
    payload.update(trace_fields())
    payload.update({key: value for key, value in fields.items() if value is not None})
    logger.log(level, json.dumps(payload, ensure_ascii=False, default=str))


@contextmanager
def span(name: str, **labels: str) -> Iterator[dict]:
    """同时写 OpenTelemetry span、指标和结构化日志。"""
    started = time.perf_counter()
    with _tracer.start_as_current_span(name) as current:
        for key, value in {**trace_fields(), **labels}.items():
            if value not in (None, ""):
                current.set_attribute(f"agi.{key}", str(value))
        try:
            yield {"trace_id": f"{current.get_span_context().trace_id:032x}"}
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 3)
            METRICS.observe(f"agi_{name}_duration_ms", duration_ms)
            log_event("span.end", span=name, duration_ms=duration_ms, **labels)
