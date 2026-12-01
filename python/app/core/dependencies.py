"""公共路由依赖：解析当前用户、服务容器和数据库连接。"""

from __future__ import annotations

import json
from collections.abc import Iterator

from fastapi import Request

from app.core.container import BackendServices
from app.core.security import AuthError, TokenIssuer


def current_user(request: Request, issuer: TokenIssuer | None = None) -> tuple[str, str]:
    """从 Bearer 令牌中解析当前用户。"""
    authorization = request.headers.get("Authorization", "")
    if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
        raise AuthError("missing_token", "缺少 Authorization 头")
    claims = (issuer or request.app.state.issuer).verify(authorization[7:].strip(), "access")
    return str(claims["sub"]), str(claims.get("username", ""))


def get_current_user(request: Request) -> tuple[str, str]:
    """为路由依赖提供当前用户。"""
    return current_user(request)


def get_services(request: Request) -> BackendServices:
    """从应用状态中取得已初始化的服务容器。"""
    return request.app.state.services


def get_db(request: Request) -> Iterator:
    """提供自动关闭的 PostgreSQL 连接。"""
    store = request.app.state.services.rag.store
    if store is None:
        raise RuntimeError("PostgreSQL is not available")
    with store.connection() as connection:
        yield connection


async def parse_body(request: Request, max_bytes: int = 1024 * 1024) -> dict:
    """读取 JSON 对象，限制请求体大小，并把格式错误统一转换为认证错误。"""
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > max_bytes:
        raise AuthError("payload_too_large", "请求体过大")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise AuthError("payload_too_large", "请求体过大")
        chunks.append(chunk)
    try:
        value = json.loads(b"".join(chunks))
        if not isinstance(value, dict):
            raise ValueError("request body must be an object")
        return value
    except (json.JSONDecodeError, ValueError):
        raise AuthError("invalid_body", "请求体格式错误") from None
