"""FastAPI entrypoint and public health endpoints."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4
import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

import psycopg

from agi_saber.auth import AuthError, AuthService, LoginResult, TokenIssuer
from agi_saber.api import register_business_routes
from agi_saber.config import Settings, load_config
from agi_saber.runtime import BackendServices, build_services
from agi_saber.user_repo import PostgresUserRepository, build_conninfo


def create_app(settings: Settings, users: object | None = None, services: BackendServices | None = None) -> FastAPI:
    if users is None:
        users = PostgresUserRepository(build_conninfo(settings.postgres))
    issuer = TokenIssuer(settings.auth.jwt_secret, settings.auth.jwt_ttl_hours, settings.auth.jwt_issuer)
    auth = AuthService(users, issuer)
    services = services or build_services(settings, Path(__file__).resolve().parents[2] / ".data")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.worker_tasks = [asyncio.create_task(worker.run()) for worker in services.workers]
        try:
            yield
        finally:
            for worker in services.workers:
                worker.stop()
            if app.state.worker_tasks:
                await asyncio.gather(*app.state.worker_tasks, return_exceptions=True)

    app = FastAPI(title="AGI-saber API", lifespan=lifespan)
    app.state.settings = settings
    app.state.users = users
    app.state.services = services
    app.state.worker_tasks = []

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    def auth_error(request: Request, code: str, message: str, status: int) -> JSONResponse:
        return JSONResponse(
            {"error": message, "code": code, "request_id": request.state.request_id},
            status_code=status,
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, error: AuthError):
        status = {"invalid_input": 400, "invalid_body": 400,
                  "user_exists": 409, "invalid_credentials": 401,
                  "missing_token": 401, "invalid_token": 401, "token_expired": 401}.get(error.code, 500)
        return auth_error(request, error.code, error.message, status)

    @app.exception_handler(psycopg.Error)
    async def handle_database_error(request: Request, error: psycopg.Error):
        return auth_error(request, "internal", "服务器内部错误", 500)

    async def credentials(request: Request) -> tuple[str, str]:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("request body must be an object")
            username, password = body.get("username", ""), body.get("password", "")
            if not isinstance(username, str) or not isinstance(password, str):
                raise ValueError("credentials must be strings")
            return username, password
        except (ValueError, KeyError, TypeError):
            raise AuthError("invalid_body", "请求体格式错误") from None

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
        authorization = request.headers.get("Authorization", "")
        if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
            raise AuthError("missing_token", "缺少 Authorization 头")
        claims = issuer.verify(authorization[7:].strip())
        return {"user_id": claims["sub"], "username": claims["username"]}

    register_business_routes(app, issuer, services)

    @app.get("/healthz", response_class=PlainTextResponse)
    def health() -> str:
        return "ok"

    @app.get("/readyz", response_class=PlainTextResponse)
    def ready() -> str:
        return "ok"

    return app


def create_default_app() -> FastAPI:
    config_file = Path(os.getenv("AGI_CONFIG", Path(__file__).resolve().parents[2] / "config" / "config.yaml"))
    return create_app(load_config(config_file))
