"""Version 1 HTTP routes."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer
from app.core.container import BackendServices
from app.utils.sse import encode_sse as _sse
from app.schemas.chat import ChatRequest


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    user = lambda request: current_user(request, issuer)
    body = parse_body

    @app.post("/api/chat")
    async def chat(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        payload = ChatRequest(message=str(data.get("message", "")), use_rag=bool(data.get("use_rag", False)))
        response = await services.agent.process(user_id, payload.message, payload.use_rag)
        return response.to_dict()

    @app.post("/api/chat/stream")
    async def chat_stream(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        payload = ChatRequest(message=str(data.get("message", "")), use_rag=bool(data.get("use_rag", False)))
        message, use_rag = payload.message, payload.use_rag

        async def events():
            yield _sse("start", {"message": message})
            async for name, payload in services.agent.stream(user_id, message, use_rag):
                yield _sse(name, payload)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})

    @app.post("/api/chat/cancel")
    async def cancel(request: Request):
        user(request)
        services.agent.cancel()
        return {"ok": True, "message": "已发送取消信号"}
