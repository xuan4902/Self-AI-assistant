"""Shared FastAPI dependencies for authenticated routes and database access."""

from __future__ import annotations

import json
from collections.abc import Iterator

from fastapi import Request

from app.core.security import AuthError, TokenIssuer
from app.core.container import BackendServices


def current_user(request: Request, issuer: TokenIssuer | None = None) -> tuple[str, str]:
    """Resolve the authenticated user from the existing Bearer token contract."""
    authorization = request.headers.get("Authorization", "")
    if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
        raise AuthError("missing_token", "缺少 Authorization 头")
    claims = (issuer or request.app.state.issuer).verify(authorization[7:].strip())
    return str(claims["sub"]), str(claims.get("username", ""))


def get_current_user(request: Request) -> tuple[str, str]:
    """Use with Depends(get_current_user) in new versioned routes."""
    return current_user(request)


def get_services(request: Request) -> BackendServices:
    """Use with Depends(get_services) to access initialized services."""
    return request.app.state.services


def get_db(request: Request) -> Iterator:
    """Use with Depends(get_db) for a managed PostgreSQL connection."""
    store = request.app.state.services.rag.store
    if store is None:
        raise RuntimeError("PostgreSQL is not available")
    with store.connection() as connection:
        yield connection


async def parse_body(request: Request) -> dict:
    """Keep malformed JSON responses compatible with the existing API."""
    try:
        value = await request.json()
        if not isinstance(value, dict):
            raise ValueError("request body must be an object")
        return value
    except (json.JSONDecodeError, ValueError):
        raise AuthError("invalid_body", "请求体格式错误") from None
