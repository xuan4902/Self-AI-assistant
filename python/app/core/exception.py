"""全局异常处理：统一错误状态、响应结构和请求 ID。"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import psycopg

from app.core.security import AuthError


logger = logging.getLogger(__name__)


def register_exception_handlers(app: FastAPI) -> None:
    """注册统一错误响应结构和状态码映射。"""

    def error_response(request: Request, code: str, message: str, status: int) -> JSONResponse:
        """构造带请求 ID 的统一错误响应。"""
        return JSONResponse(
            {"error": message, "code": code, "request_id": request.state.request_id},
            status_code=status,
        )

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, error: AuthError):
        """把认证错误码映射为 HTTP 状态码。"""
        status = {"invalid_input": 400, "invalid_body": 400,
                  "user_exists": 409, "invalid_credentials": 401,
                  "missing_token": 401, "invalid_token": 401,
                  "token_expired": 401}.get(error.code, 500)
        return error_response(request, error.code, error.message, status)

    @app.exception_handler(psycopg.Error)
    async def handle_database_error(request: Request, error: psycopg.Error):
        """记录数据库异常并隐藏内部细节。"""
        logger.exception("PostgreSQL request failed", exc_info=error)
        return error_response(request, "internal", "服务器内部错误", 500)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception):
        """兜底处理未捕获异常。"""
        logger.exception("Unhandled request error", exc_info=error)
        return error_response(request, "internal", "服务器内部错误", 500)
