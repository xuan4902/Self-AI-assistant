"""Authenticated business HTTP and SSE routes."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from agi_saber.auth import AuthError, TokenIssuer
from agi_saber.runtime import BackendServices
from agi_saber.tools import mcp_tool


def register_business_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    def user(request: Request) -> tuple[str, str]:
        authorization = request.headers.get("Authorization", "")
        if not authorization.lower().startswith("bearer ") or not authorization[7:].strip():
            raise AuthError("missing_token", "缺少 Authorization 头")
        claims = issuer.verify(authorization[7:].strip())
        return str(claims["sub"]), str(claims.get("username", ""))

    async def body(request: Request) -> dict:
        try:
            value = await request.json()
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (json.JSONDecodeError, ValueError):
            raise AuthError("invalid_body", "请求体格式错误") from None

    @app.post("/api/chat")
    async def chat(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        response = await services.agent.process(user_id, str(data.get("message", "")), bool(data.get("use_rag", False)))
        return response.to_dict()

    @app.post("/api/chat/stream")
    async def chat_stream(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        message, use_rag = str(data.get("message", "")), bool(data.get("use_rag", False))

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

    @app.post("/api/upload")
    async def upload(request: Request):
        user(request)
        content_type = request.headers.get("content-type", "")
        filename, parser, pages, needs_ocr = "upload.txt", "text", 0, False
        if content_type.lower().startswith("multipart/form-data"):
            form = await request.form()
            uploaded = form.get("file")
            if uploaded is None:
                return PlainTextResponse("file is required", status_code=400)
            filename = getattr(uploaded, "filename", "upload.txt") or "upload.txt"
            raw = await uploaded.read()
            text, parser, pages, needs_ocr = _parse_upload(filename, raw)
        else:
            data = await body(request)
            text = str(data.get("content", ""))
        if not text.strip() and not needs_ocr:
            return PlainTextResponse("document content is empty", status_code=400)
        if needs_ocr:
            return {"filename": filename, "content_type": content_type, "parser": parser, "pages": pages,
                    "text_chars": len(text), "needs_ocr": True, "chunk_count": 0, "parent_count": 0,
                    "indexed_count": 0, "doc_hash": "", "chunks": None,
                    "message": "PDF 文本抽取结果过少，可能是扫描件，需要 OCR 后再入库"}
        result = services.rag.ingest(text)
        value = result.to_dict()
        value.update({"filename": filename, "content_type": content_type or "text/plain", "parser": parser,
                      "pages": pages, "text_chars": len(text), "needs_ocr": False, "chunks": services.rag.chunks()})
        return value

    @app.post("/api/docs/delete")
    async def delete_doc(request: Request):
        user(request)
        data = await body(request)
        doc_hash = str(data.get("doc_hash", ""))
        if not doc_hash:
            return PlainTextResponse("doc_hash is required", status_code=400)
        services.rag.delete(doc_hash)
        return {"ok": True, "doc_hash": doc_hash}

    @app.get("/api/documents")
    async def list_documents(request: Request):
        user(request)
        return {"documents": services.documents.list()}

    @app.post("/api/documents")
    async def create_document(request: Request):
        user(request)
        try:
            return services.documents.write(await body(request))
        except (ValueError, KeyError) as error:
            return PlainTextResponse(str(error), status_code=400)

    @app.get("/api/documents/{document_id}")
    async def get_document(document_id: str, request: Request):
        user(request)
        try:
            document, version = services.documents.get(document_id)
            return {"document": document, "version": version}
        except KeyError as error:
            return PlainTextResponse(str(error), status_code=404)

    @app.post("/api/documents/{document_id}/ingest")
    async def ingest_document(document_id: str, request: Request):
        user(request)
        try:
            data = await body(request)
            return services.documents.ingest(document_id, str(data.get("version_id", ""))).to_dict()
        except (KeyError, RuntimeError) as error:
            return PlainTextResponse(str(error), status_code=400)

    @app.get("/api/memory")
    async def memory(request: Request):
        user_id, _ = user(request)
        return services.memory.state(user_id)

    @app.get("/api/memory/quarantined")
    async def quarantined(request: Request):
        user_id, _ = user(request)
        return {"items": services.memory.quarantined(user_id)}

    @app.post("/api/memory/quarantine")
    async def quarantine(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.quarantine(user_id, memory_id, str(data.get("reason") or "manual")), "id": memory_id}

    @app.post("/api/memory/unquarantine")
    async def unquarantine(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.unquarantine(user_id, memory_id), "id": memory_id}

    @app.get("/api/memory/superseded")
    async def superseded(request: Request):
        user_id, _ = user(request)
        return {"items": services.memory.superseded(user_id)}

    @app.get("/api/tools")
    async def tools(request: Request):
        user(request)
        return services.tools.infos()

    @app.post("/api/tools/mcp")
    async def register_mcp(request: Request):
        user(request)
        data = await body(request)
        if not data.get("name") or not data.get("endpoint"):
            return PlainTextResponse("name and endpoint are required", status_code=400)
        try:
            tool = mcp_tool(str(data["name"]), str(data.get("description", "")), str(data["endpoint"]), data.get("params") or [])
        except ValueError as error:
            return PlainTextResponse(str(error), status_code=400)
        services.tools.register(tool)
        return {"ok": True, "name": tool.name}

    @app.get("/api/skills/marketplace")
    async def marketplace(request: Request):
        user(request)
        return services.skills.marketplace()

    @app.get("/api/skills/installed")
    async def installed(request: Request):
        user_id, _ = user(request)
        return {"skills": services.skills.installed(user_id)}

    @app.post("/api/skills/install")
    async def install(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        skill_id = str(data.get("skill_id", ""))
        if not skill_id:
            return PlainTextResponse("skill_id is required", status_code=400)
        try:
            services.skills.install(user_id, skill_id)
        except KeyError:
            return PlainTextResponse("广场中找不到该 skill", status_code=404)
        return {"ok": True, "skill_id": skill_id}

    @app.post("/api/skills/uninstall")
    async def uninstall(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        skill_id = str(data.get("skill_id", ""))
        return {"ok": services.skills.uninstall(user_id, skill_id), "skill_id": skill_id}

    @app.post("/api/skills/toggle")
    async def toggle(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        skill_id, enabled = str(data.get("skill_id", "")), bool(data.get("enabled", False))
        return {"ok": services.skills.toggle(user_id, skill_id, enabled), "skill_id": skill_id, "enabled": enabled}

    @app.get("/api/snapshots")
    async def snapshots(request: Request):
        user(request)
        return [{"index": index, "timestamp": snap["timestamp"], "steps": len(snap["state"]["steps"])} for index, snap in enumerate(services.agent.snapshots)]

    @app.get("/api/status")
    async def status(request: Request):
        user_id, _ = user(request)
        return services.status(user_id)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _parse_upload(filename: str, raw: bytes) -> tuple[str, str, int, bool]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
            from io import BytesIO
            reader = PdfReader(BytesIO(raw))
            text = "\n\n".join(page.extract_text() or "" for page in reader.pages).strip()
            return text, "pdf", len(reader.pages), len(text) < 20
        except Exception:
            return "", "pdf", 0, True
    return raw.decode("utf-8", errors="replace"), "text", 0, False
