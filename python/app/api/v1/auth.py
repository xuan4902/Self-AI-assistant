"""认证接口：注册、登录和当前用户查询。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool

from app.core.dependencies import current_user, parse_body
from app.core.security import AuthError, AuthService, LoginResult, TokenIssuer


def register_routes(app: FastAPI, auth: AuthService, issuer: TokenIssuer, limiter=None) -> None:
    """注册认证路由，并保持统一的令牌响应结构。"""

    async def credentials(request: Request) -> tuple[str, str]:
        """读取并校验请求中的用户名和密码字段。"""
        body = await parse_body(request)
        username, password = body.get("username", ""), body.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthError("invalid_body", "请求体格式错误")
        return username, password

    async def login_guard(request: Request) -> None:
        """按客户端 IP 限制登录尝试，避免撞库拖垮 bcrypt 校验。"""
        if limiter is None:
            return
        caller = "login:" + (request.client.host if request.client else "unknown")
        allowed, retry_after = await run_in_threadpool(limiter.allow, caller)
        if not allowed:
            raise AuthError("rate_limited", f"登录尝试过多，请在 {retry_after} 秒后重试")

    def login_response(result: LoginResult) -> dict:
        """把登录结果整理为接口响应。"""
        return {
            "token": result.token,
            "expires_at": result.expires_at.isoformat().replace("+00:00", "Z"),
            "refresh_token": result.refresh_token,
            "refresh_expires_at": result.refresh_expires_at.isoformat().replace("+00:00", "Z")
            if result.refresh_expires_at else None,
            "user_id": result.user_id,
            "username": result.username,
        }

    async def token_body(request: Request) -> str:
        """读取 refresh 或 revoke 请求中的令牌字段。"""
        body = await parse_body(request)
        token = body.get("refresh_token", "")
        if not isinstance(token, str) or not token:
            raise AuthError("invalid_body", "缺少 refresh_token")
        return token

    @app.post("/api/auth/register")
    async def register(request: Request):
        """注册用户并签发访问令牌。"""
        await login_guard(request)
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.register, username, password))

    @app.post("/api/auth/login")
    async def login(request: Request):
        """校验用户凭据并签发访问令牌。"""
        await login_guard(request)
        username, password = await credentials(request)
        return login_response(await run_in_threadpool(auth.login, username, password))

    @app.get("/api/auth/me")
    async def me(request: Request):
        """返回当前令牌对应的用户信息。"""
        user_id, username = current_user(request, issuer)
        return {"user_id": user_id, "username": username}

    @app.post("/api/auth/refresh")
    async def refresh(request: Request):
        """用一次性 refresh token 轮换新的 access/refresh 令牌。"""
        token = await token_body(request)
        return login_response(await run_in_threadpool(auth.refresh, token))

    @app.post("/api/auth/revoke")
    async def revoke(request: Request):
        """撤销 refresh 会话；重复撤销保持幂等。"""
        token = await token_body(request)
        revoked = await run_in_threadpool(auth.revoke, token)
        return {"ok": True, "revoked": revoked}
