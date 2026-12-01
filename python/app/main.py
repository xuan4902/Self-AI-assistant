"""HTTP 服务入口：装配依赖、管理后台任务并注册全部路由。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

from app.api.v1.auth import register_routes as register_auth_routes
from app.api.v1.routes import register_business_routes
from app.core.container import BackendServices, build_services
from app.core.exception import register_exception_handlers
from app.core.metrics import METRICS
from app.core.observability import configure_logging
from app.core.rate_limit import build_rate_limiter
from app.core.security import AuthError, AuthService, TokenIssuer, UserRepository
from app.core.settings import Settings, load_config
from app.core.tracing import bind_trace, configure_tracing, reset_trace, span
from app.crud.auth_sessions import PostgresAuthSessions
from app.crud.users import PostgresUserRepository, SQLiteUserRepository, build_conninfo

logger = logging.getLogger(__name__)


def create_app(settings: Settings, users: UserRepository | None = None, services: BackendServices | None = None) -> FastAPI:
    """创建可注入依赖的应用实例，测试和生产环境共用同一条装配路径。"""
    configure_logging()
    configure_tracing()
    if users is None:
        users = PostgresUserRepository(build_conninfo(settings.postgres))
    issuer = TokenIssuer(settings.auth.jwt_secret, settings.auth.jwt_ttl_hours, settings.auth.jwt_issuer)
    sessions = None
    if settings.postgres:
        try:
            sessions = PostgresAuthSessions(build_conninfo(settings.postgres))
        except Exception:
            logger.warning("refresh 会话表不可用，回退到单进程会话存储", exc_info=True)
    auth = AuthService(users, issuer, sessions)
    services = services or build_services(settings, Path(__file__).resolve().parents[2] / ".data")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """随应用启动和停止投影任务。"""
        # 投影任务与 HTTP 服务共用生命周期，退出时先发停止信号，再等待任务收尾。
        app.state.worker_tasks = [asyncio.create_task(worker.run()) for worker in services.workers]
        try:
            yield
        finally:
            for worker in services.workers:
                worker.stop()
            if app.state.worker_tasks:
                await asyncio.gather(*app.state.worker_tasks, return_exceptions=True)

    app = FastAPI(title="AGI-saber API", lifespan=lifespan)
    if settings.cors.origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors.origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )
    app.state.settings = settings
    app.state.users = users
    app.state.issuer = issuer
    app.state.services = services
    app.state.worker_tasks = []
    app.state.chat_limiter = build_rate_limiter(settings, settings.rate_limit.limit, settings.rate_limit.window_seconds)
    app.state.login_limiter = build_rate_limiter(settings, settings.auth.login_limit, settings.auth.login_window_seconds)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        """为请求生成链路标识、执行限流并记录低基数指标。"""
        # 请求 ID 同时写入响应头和错误响应，便于沿一条请求链排查问题。
        request.state.request_id = str(uuid4())
        token = bind_trace(request_id=request.state.request_id)
        started = time.perf_counter()
        status_code = 500
        try:
            if request.url.path in {"/api/chat", "/api/chat/stream"}:
                caller = "ip:" + (request.client.host if request.client else "unknown")
                credential = request.headers.get("Authorization", "")
                if credential.lower().startswith("bearer "):
                    try:
                        caller = "user:" + str(issuer.verify(credential[7:].strip())["sub"])
                    except AuthError:
                        pass
                allowed, retry_after = await run_in_threadpool(app.state.chat_limiter.allow, caller)
                if not allowed:
                    METRICS.inc("agi_rate_limited_total", scope="chat")
                    response = JSONResponse(
                        {"error": "请求过于频繁", "code": "rate_limited", "request_id": request.state.request_id},
                        status_code=429, headers={"Retry-After": str(retry_after)},
                    )
                else:
                    with span("http.request", route=request.url.path):
                        response = await call_next(request)
            else:
                with span("http.request", route=request.url.path):
                    response = await call_next(request)
            status_code = response.status_code
        except Exception:
            METRICS.inc("agi_http_requests_total", method=request.method, route="unhandled", status="500")
            raise
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 3)
            route = getattr(request.scope.get("route"), "path", request.url.path)
            METRICS.inc("agi_http_requests_total", method=request.method, route=route, status=str(status_code))
            METRICS.observe("agi_http_duration_ms", duration_ms, method=request.method, route=route)
            logger.info(json.dumps({
                "event": "http_request", "request_id": request.state.request_id,
                "path": request.url.path, "method": request.method,
                "status": status_code, "duration_ms": duration_ms,
            }, ensure_ascii=False))
            reset_trace(token)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    register_exception_handlers(app)
    register_auth_routes(app, auth, issuer, app.state.login_limiter)

    register_business_routes(app, issuer, services)

    @app.get("/healthz", response_class=PlainTextResponse)
    def health() -> str:
        """返回进程存活状态。"""
        return "ok"

    @app.get("/readyz")
    async def ready():
        """检查数据库、模型配置和投影 worker，未就绪时返回 503 与明细。"""
        checks = await services.readiness()
        for task in app.state.worker_tasks:
            if task.done() and not task.cancelled():
                try:
                    error = task.exception()
                except asyncio.CancelledError:
                    error = None
                if error is not None:
                    checks["worker_task"] = "error"
        if any(value == "error" for value in checks.values()):
            return JSONResponse({"status": "not_ready", "checks": checks}, status_code=503)
        return PlainTextResponse("ok")

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics() -> str:
        """导出 Prometheus 文本格式指标，不包含用户原文与密钥。"""
        return METRICS.render()

    return app


def create_default_app() -> FastAPI:
    """从默认配置文件创建生产应用。"""
    config_file = Path(os.getenv("AGI_CONFIG", Path(__file__).resolve().parents[2] / "config" / "config.yaml"))
    settings = load_config(config_file)
    if os.getenv("AGI_ENV", "production") == "development":
        data_dir = Path(__file__).resolve().parents[2] / ".data"
        users = SQLiteUserRepository(data_dir / "users.sqlite3")
        return create_app(settings, users=users, services=build_services(settings, data_dir))
    return create_app(settings)
