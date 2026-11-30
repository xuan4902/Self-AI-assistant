"""Global error handlers shared by all API versions."""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import psycopg

from app.core.security import AuthError


logger = logging.getLogger(__name__)


def register_exception_handlers(app: FastAPI) -> None:
    """Install the Go compatible error envelope and status mapping."""

    def error_response(request: Request, code: str, message: str, status: int) -> JSONResponse:
        return JSONResponse(
            {"error": message, "code": code, "request_id": request.state.request_id},
            status_code=status,
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, error: AuthError):
        status = {"invalid_input": 400, "invalid_body": 400,
                  "user_exists": 409, "invalid_credentials": 401,
                  "missing_token": 401, "invalid_token": 401,
                  "token_expired": 401}.get(error.code, 500)
        return error_response(request, error.code, error.message, status)

    @app.exception_handler(psycopg.Error)
    async def handle_database_error(request: Request, error: psycopg.Error):
        logger.exception("PostgreSQL request failed", exc_info=error)
        return error_response(request, "internal", "服务器内部错误", 500)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception):
        logger.exception("Unhandled request error", exc_info=error)
        return error_response(request, "internal", "服务器内部错误", 500)
