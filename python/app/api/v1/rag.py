"""RAG 与文档接口：上传、删除、版本读取和知识库摄取。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from app.core.container import BackendServices
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer
from app.schemas.rag import DeleteDocumentRequest, IngestDocumentRequest
from app.utils.file_parser import parse_pages as _parse_pages


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    """注册文件上传、RAG 分块和文档版本接口。"""
    user = lambda request: current_user(request, issuer)
    body = parse_body

    @app.post("/api/upload")
    async def upload(request: Request):
        """解析上传内容并写入 RAG 索引；超限在业务层之前直接拒绝。"""
        user_id, _ = user(request)
        limits = services.settings.upload
        content_type = request.headers.get("content-type", "")
        filename, parser, pages, needs_ocr = "upload.txt", "text", 0, False
        page_offsets: list[int] = []
        if content_type.lower().startswith("multipart/form-data"):
            # 先看 Content-Length，避免把超大 multipart 先落盘再拒绝。
            length = request.headers.get("content-length", "")
            if length.isdigit() and int(length) > limits.max_bytes + 1024 * 1024:
                return PlainTextResponse("file is too large", status_code=413)
            form = await request.form(max_files=1, max_fields=1)
            uploaded = form.get("file")
            if uploaded is None:
                return PlainTextResponse("file is required", status_code=400)
            filename = getattr(uploaded, "filename", "upload.txt") or "upload.txt"
            suffix = Path(filename).suffix.lower()
            if suffix not in set(limits.allowed_suffixes):
                return PlainTextResponse("unsupported file type", status_code=400)
            mime = str(getattr(uploaded, "content_type", "") or "").lower()
            if mime and mime not in set(limits.allowed_content_types):
                return PlainTextResponse("unsupported MIME type", status_code=400)
            raw = await _read_limited(uploaded, limits.max_bytes)
            if raw is None:
                return PlainTextResponse("file is too large", status_code=413)
            try:
                text, parser, pages, needs_ocr, page_offsets = await asyncio.wait_for(
                    asyncio.to_thread(_parse_pages, filename, raw, limits.max_pages, limits.max_bytes),
                    timeout=limits.parse_timeout_seconds,
                )
            except TimeoutError:
                return PlainTextResponse("file parsing timed out", status_code=400)
            except ValueError as error:
                return PlainTextResponse(str(error), status_code=413)
        else:
            data = await body(request)
            text = str(data.get("content", ""))
            if len(text.encode("utf-8")) > limits.max_bytes:
                return PlainTextResponse("file is too large", status_code=413)
        if not text.strip() and not needs_ocr:
            return PlainTextResponse("document content is empty", status_code=400)
        if needs_ocr:
            return {"filename": filename, "content_type": content_type, "parser": parser, "pages": pages,
                    "text_chars": len(text), "needs_ocr": True, "chunk_count": 0, "parent_count": 0,
                    "indexed_count": 0, "doc_hash": "", "chunks": None,
                    "message": "PDF 文本抽取结果过少，可能是扫描件，需要 OCR 后再入库"}
        result = services.rag.ingest(text, {"user_id": user_id, "page_offsets": page_offsets})
        value = result.to_dict()
        value.update({"filename": filename, "content_type": content_type or "text/plain", "parser": parser,
                      "pages": pages, "text_chars": len(text), "needs_ocr": False, "chunks": services.rag.chunks(user_id)})
        return value

    @app.post("/api/docs/delete")
    async def delete_doc(request: Request):
        """按文档摘要删除全部 RAG 分块。"""
        user_id, _ = user(request)
        data = await body(request)
        doc_hash = DeleteDocumentRequest(doc_hash=str(data.get("doc_hash", ""))).doc_hash
        if not doc_hash:
            return PlainTextResponse("doc_hash is required", status_code=400)
        try:
            services.rag.delete(doc_hash, user_id=user_id)
        except PermissionError:
            return PlainTextResponse("document not found", status_code=404)
        return {"ok": True, "doc_hash": doc_hash}

    @app.get("/api/documents")
    async def list_documents(request: Request):
        """列出文档库中的全部文档。"""
        user_id, _ = user(request)
        return {"documents": [item for item in services.documents.list() if item.get("created_by") == user_id]}

    @app.post("/api/documents")
    async def create_document(request: Request):
        """创建文档或追加新版本。"""
        user_id, _ = user(request)
        try:
            data = await body(request)
            if data.get("document_id"):
                existing, _ = services.documents.get(str(data["document_id"]))
                if existing.get("created_by") != user_id:
                    return PlainTextResponse("document not found", status_code=404)
            data["created_by"] = user_id
            return services.documents.write(data)
        except (ValueError, KeyError) as error:
            return PlainTextResponse(str(error), status_code=400)

    @app.get("/api/documents/{document_id}")
    async def get_document(document_id: str, request: Request):
        """读取文档及其当前版本。"""
        user_id, _ = user(request)
        try:
            document, version = services.documents.get(document_id)
            if document.get("created_by") != user_id:
                return PlainTextResponse("document not found", status_code=404)
            return {"document": document, "version": version}
        except KeyError as error:
            return PlainTextResponse(str(error), status_code=404)

    @app.post("/api/documents/{document_id}/ingest")
    async def ingest_document(document_id: str, request: Request):
        """把指定文档版本写入 RAG 索引。"""
        user_id, _ = user(request)
        try:
            document, _ = services.documents.get(document_id)
            if document.get("created_by") != user_id:
                return PlainTextResponse("document not found", status_code=404)
            data = await body(request)
            payload = IngestDocumentRequest(version_id=str(data.get("version_id", "")))
            return services.documents.ingest(document_id, payload.version_id).to_dict()
        except (KeyError, RuntimeError, ValueError) as error:
            return PlainTextResponse(str(error), status_code=400)


async def _read_limited(uploaded, max_bytes: int) -> bytes | None:
    """按块流式读取上传文件，超过上限立即停止，避免一次性吃满内存。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await uploaded.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)
