"""会话接口：列表、详情、改名、删除与历史翻页。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.container import BackendServices
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    """注册服务端会话管理接口，全部按当前用户隔离。"""
    user = lambda request: current_user(request, issuer)

    def store():
        """会话服务缺失时明确报 503，而不是返回空列表掩盖问题。"""
        return services.conversations

    @app.get("/api/conversations")
    async def list_conversations(request: Request, limit: int = 50, offset: int = 0):
        """列出当前用户会话及最后一条消息摘要。"""
        user_id, _ = user(request)
        service = store()
        if service is None:
            return JSONResponse({"error": "conversation_store_unavailable"}, status_code=503)
        return {"items": service.list_all(user_id, limit, offset)}

    @app.post("/api/conversations")
    async def create_conversation(request: Request):
        """新建空会话，供前端在发送首条消息前占位。"""
        user_id, _ = user(request)
        service = store()
        if service is None:
            return JSONResponse({"error": "conversation_store_unavailable"}, status_code=503)
        data = await parse_body(request) if request.headers.get("content-length", "0") != "0" else {}
        return service.create(user_id, str(data.get("title") or ""))

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str, request: Request, limit: int = 30, before_id: int = 0):
        """返回会话元数据和最近消息，before_id 用于向前翻页。"""
        user_id, _ = user(request)
        service = store()
        if service is None:
            return JSONResponse({"error": "conversation_store_unavailable"}, status_code=503)
        conversation = service.get(user_id, conversation_id)
        if not conversation:
            return JSONResponse({"error": "conversation_not_found"}, status_code=404)
        return {
            "conversation": conversation,
            "messages": service.messages(user_id, conversation_id, limit, before_id or None),
        }

    @app.patch("/api/conversations/{conversation_id}")
    async def rename_conversation(conversation_id: str, request: Request):
        """重命名会话。"""
        user_id, _ = user(request)
        service = store()
        if service is None:
            return JSONResponse({"error": "conversation_store_unavailable"}, status_code=503)
        data = await parse_body(request)
        if not service.rename(user_id, conversation_id, str(data.get("title") or "")):
            return JSONResponse({"error": "conversation_not_found"}, status_code=404)
        return {"ok": True, "conversation": service.get(user_id, conversation_id)}

    @app.delete("/api/conversations/{conversation_id}")
    async def delete_conversation(conversation_id: str, request: Request):
        """删除会话及其消息。"""
        user_id, _ = user(request)
        service = store()
        if service is None:
            return JSONResponse({"error": "conversation_store_unavailable"}, status_code=503)
        if not service.delete(user_id, conversation_id):
            return JSONResponse({"error": "conversation_not_found"}, status_code=404)
        return {"ok": True}
