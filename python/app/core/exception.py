"""全局异常处理：统一错误状态、响应结构和请求 ID。"""

import logging

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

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

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, error: RequestValidationError):
        """把输入校验错误映射为 400；消息过长明确返回 413。"""
        errors = error.errors()
        too_large = any(
            item.get("type") == "string_too_long" and "message" in item.get("loc", ())
            for item in errors
        )
        summary = errors[0].get("msg", "请求参数不合法") if errors else "请求参数不合法"
        if too_large:
            return error_response(request, "payload_too_large", "消息长度超过限制", 413)
        return error_response(request, "invalid_input", summary, 400)

    @app.exception_handler(AuthError)
    async def handle_auth_error(request: Request, error: AuthError):
        """把认证错误码映射为 HTTP 状态码。"""
        status = {"invalid_input": 400, "invalid_body": 400,
                  "payload_too_large": 413, "rate_limited": 429,
                  "not_found": 404,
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
