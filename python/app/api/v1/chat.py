"""对话接口：同步响应、SSE 事件流和任务取消。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer
from app.core.container import BackendServices
from app.utils.sse import encode_sse as _sse
from app.schemas.chat import ChatRequest


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    """注册同步对话、流式对话和取消接口。"""
    user = lambda request: current_user(request, issuer)
    body = parse_body

    @app.post("/api/chat")
    async def chat(request: Request):
        """处理一次同步对话请求。"""
        user_id, _ = user(request)
        data = await body(request)
        payload = ChatRequest(message=str(data.get("message", "")), use_rag=bool(data.get("use_rag", False)))
        response = await services.agent.process(
            user_id, payload.message, payload.use_rag,
            request_id=getattr(request.state, "request_id", ""),
        )
        return response.to_dict()

    @app.post("/api/chat/stream")
    async def chat_stream(request: Request):
        """以 SSE 事件流返回对话过程。"""
        user_id, _ = user(request)
        data = await body(request)
        payload = ChatRequest(message=str(data.get("message", "")), use_rag=bool(data.get("use_rag", False)))
        message, use_rag = payload.message, payload.use_rag

        async def events():
            """按前端约定顺序生成对话事件。"""
            # 事件顺序是前端状态机的一部分：先声明请求，再发送路由、步骤和 token。
            run_id = services.agent.open_run(user_id, getattr(request.state, "request_id", ""))
            try:
                yield _sse("start", {"message": message, "run_id": run_id})
                async for name, payload in services.agent.stream(user_id, message, use_rag, run_id=run_id):
                    yield _sse(name, payload)
            finally:
                services.agent.abort_run(user_id, run_id)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive"})

    @app.post("/api/chat/cancel")
    async def cancel(request: Request):
        """向当前 Agent 请求发送取消信号。"""
        user_id, _ = user(request)
        data = await body(request) if request.headers.get("content-length", "0") != "0" else {}
        cancelled = services.agent.cancel(user_id, str(data["run_id"]) if data.get("run_id") else None)
        return {"ok": True, "cancelled": cancelled, "message": "已发送取消信号" if cancelled else "未找到可取消的运行"}
