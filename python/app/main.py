"""FastAPI entrypoint and public health endpoints."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4
import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from app.core.security import AuthService, TokenIssuer
from app.api.v1.auth import register_routes as register_auth_routes
from app.api.v1.routes import register_business_routes
from app.core.settings import Settings, load_config
from app.core.container import BackendServices, build_services
from app.core.exception import register_exception_handlers
from app.crud.users import PostgresUserRepository, build_conninfo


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
    app.state.issuer = issuer
    app.state.services = services
    app.state.worker_tasks = []

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    register_exception_handlers(app)
    register_auth_routes(app, auth, issuer)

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
