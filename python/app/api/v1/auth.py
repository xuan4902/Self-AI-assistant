"""认证接口：注册、登录和当前用户查询。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool

from app.core.dependencies import current_user, parse_body
from app.core.security import AuthError, AuthService, LoginResult, TokenIssuer


def register_routes(app: FastAPI, auth: AuthService, issuer: TokenIssuer) -> None:
    """注册认证路由，并保持统一的令牌响应结构。"""

    async def credentials(request: Request) -> tuple[str, str]:
        """读取并校验请求中的用户名和密码字段。"""
        body = await parse_body(request)
        username, password = body.get("username", ""), body.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthError("invalid_body", "请求体格式错误")
        return username, password

    def login_response(result: LoginResult) -> dict:
        """把登录结果整理为接口响应。"""
        return {
            "token": result.token,
            "expires_at": result.expires_at.isoformat().replace("+00:00", "Z"),
            "user_id": result.user_id,
            "username": result.username,
        }

    @app.post("/api/auth/register")
    async def register(request: Request):
        """注册用户并签发访问令牌。"""
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.register, username, password))

    @app.post("/api/auth/login")
    async def login(request: Request):
        """校验用户凭据并签发访问令牌。"""
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.login, username, password))

    @app.get("/api/auth/me")
    async def me(request: Request):
        """返回当前令牌对应的用户信息。"""
        user_id, username = current_user(request, issuer)
        return {"user_id": user_id, "username": username}
