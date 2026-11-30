"""Registration, login and current-user endpoints."""

from __future__ import annotations

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool

from app.core.dependencies import current_user, parse_body
from app.core.security import AuthError, AuthService, LoginResult, TokenIssuer


def register_routes(app: FastAPI, auth: AuthService, issuer: TokenIssuer) -> None:
    """Register the original authentication paths and response shapes."""

    async def credentials(request: Request) -> tuple[str, str]:
        body = await parse_body(request)
        username, password = body.get("username", ""), body.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthError("invalid_body", "请求体格式错误")
        return username, password

    def login_response(result: LoginResult) -> dict:
        return {
            "token": result.token,
            "expires_at": result.expires_at.isoformat().replace("+00:00", "Z"),
            "user_id": result.user_id,
            "username": result.username,
        }

    @app.post("/api/auth/register")
    async def register(request: Request):
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.register, username, password))

    @app.post("/api/auth/login")
    async def login(request: Request):
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.login, username, password))

    @app.get("/api/auth/me")
    async def me(request: Request):
        user_id, username = current_user(request, issuer)
        return {"user_id": user_id, "username": username}
