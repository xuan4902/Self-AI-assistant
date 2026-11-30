"""Version 1 HTTP routes."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer
from app.core.container import BackendServices
from app.utils.file_parser import parse_upload as _parse_upload
from app.schemas.rag import DeleteDocumentRequest, IngestDocumentRequest


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    user = lambda request: current_user(request, issuer)
    body = parse_body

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
        doc_hash = DeleteDocumentRequest(doc_hash=str(data.get("doc_hash", ""))).doc_hash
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
            payload = IngestDocumentRequest(version_id=str(data.get("version_id", "")))
            return services.documents.ingest(document_id, payload.version_id).to_dict()
        except (KeyError, RuntimeError) as error:
            return PlainTextResponse(str(error), status_code=400)
