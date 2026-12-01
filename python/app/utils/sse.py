"""按前端约定的 SSE 格式编码事件。"""

import json


def encode_sse(event: str, data: dict) -> str:
    """把事件名称和数据编码为单条 SSE 消息。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
