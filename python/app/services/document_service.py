"""版本化文档库：保存正文与元数据，并支持指定版本写入 RAG。"""

from __future__ import annotations

import builtins
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.rag_service import IngestResult, RAGEngine


def _now() -> str:
    """返回 UTC 格式的当前时间。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _id(prefix: str) -> str:
    """生成带业务前缀的随机标识。"""
    return f"{prefix}_{secrets.token_hex(8)}"


class DocumentLibrary:
    """使用本地文件保存文档索引和版本正文。"""

    def __init__(self, base_dir: Path, rag: RAGEngine | None = None) -> None:
        """设置文档目录和可选的 RAG 服务。"""
        self.base_dir = Path(base_dir)
        self.rag = rag
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def write(self, request: dict) -> dict:
        """创建文档或追加版本，并可立即写入 RAG。"""
        title = str(request.get("title", "")).strip()
        content = str(request.get("content_md", "")).strip()
        if not title or not content:
            raise ValueError("title and content_md are required")
        index = self._load_index()
        document_id = str(request.get("document_id", "")).strip()
        created = not document_id
        document: dict[str, Any]
        if created:
            document_id = _id("doc")
            now = _now()
            document = {
                "id": document_id, "title": title,
                "doc_type": str(request.get("doc_type") or "note"),
                "source": str(request.get("source") or "agent_generated"),
                "status": "active", "created_by": str(request.get("created_by") or "agent"),
                "created_at": now, "updated_at": now,
                "latest_version": 0, "latest_version_id": "",
            }
            index.append(document)
        else:
            found = next((item for item in index if item["id"] == document_id), None)
            if found is None:
                raise KeyError(f"document not found: {document_id}")
            document = found
        version_id = _id("ver")
        version = {
            "id": version_id, "document_id": document_id,
            "version": int(document["latest_version"]) + 1,
            "content_md": content, "summary": str(request.get("summary", "")).strip(),
            "metadata": request.get("metadata") or {}, "created_at": _now(),
        }
        document.update({
            "title": title,
            "doc_type": str(request.get("doc_type") or document.get("doc_type") or "note"),
            "source": str(request.get("source") or document.get("source") or "agent_generated"),
            "updated_at": _now(), "latest_version": version["version"],
            "latest_version_id": version_id,
        })
        directory = self.base_dir / document_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{version_id}.json").write_text(json.dumps(version, ensure_ascii=False, indent=2), encoding="utf-8")
        (directory / f"{version_id}.md").write_text(content, encoding="utf-8")
        self._save_index(index)
        result = {"document": dict(document), "version": version, "created": created}
        if request.get("ingest_to_rag") and self.rag:
            result["ingest"] = self.ingest(document_id, version_id).to_dict()
        return result

    def list(self) -> list[dict]:
        """按更新时间倒序列出文档。"""
        return sorted(self._load_index(), key=lambda item: item["updated_at"], reverse=True)

    def get(self, document_id: str) -> tuple[dict, dict]:
        """读取文档元数据和最新版本。"""
        document = next((item for item in self._load_index() if item["id"] == document_id), None)
        if document is None:
            raise KeyError(f"document not found: {document_id}")
        return dict(document), self.get_version(document["latest_version_id"])

    def get_version(self, version_id: str) -> dict:
        """从本地文件读取指定版本。"""
        for document in self._load_index():
            path = self.base_dir / document["id"] / f"{version_id}.json"
            if path.exists():
                version = json.loads(path.read_text(encoding="utf-8"))
                md = path.with_suffix(".md")
                if md.exists():
                    version["content_md"] = md.read_text(encoding="utf-8")
                return version
        raise KeyError(f"version not found: {version_id}")

    def ingest(self, document_id: str, version_id: str = "") -> IngestResult:
        """把指定版本或最新版本写入 RAG。"""
        if self.rag is None:
            raise RuntimeError("RAG is not available")
        document, latest = self.get(document_id)
        version = self.get_version(version_id) if version_id else latest
        if version["document_id"] != document_id:
            raise ValueError("version does not belong to document")
        return self.rag.ingest(version["content_md"], {
            "document_id": document_id, "version_id": version["id"],
            "section": version.get("summary", ""), "user_id": document.get("created_by", ""),
            "page_offsets": (version.get("metadata") or {}).get("page_offsets", []),
        })

    def _load_index(self) -> builtins.list[dict[str, Any]]:
        """读取本地文档索引；文件不存在或结构异常时返回空列表。"""
        path = self.base_dir / "index.json"
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        documents = data.get("documents", [])
        return documents if isinstance(documents, list) else []

    def _save_index(self, documents: builtins.list[dict[str, Any]]) -> None:
        """通过临时文件原子替换文档索引。"""
        path = self.base_dir / "index.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"documents": documents}, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)


class PostgresDocumentLibrary:
    """使用 PostgreSQL 仓储保存文档及版本。"""

    def __init__(self, store, rag: RAGEngine | None = None) -> None:
        """绑定数据仓储和可选的 RAG 服务。"""
        self.store = store
        self.rag = rag

    def write(self, request: dict) -> dict:
        """写入文档版本，并按请求选择是否摄取。"""
        result = self.store.write_document(request)
        if request.get("ingest_to_rag") and self.rag:
            result["ingest"] = self.ingest(result["document"]["id"], result["version"]["id"]).to_dict()
        return result

    def list(self) -> list[dict]:
        """列出仓储中的有效文档。"""
        return self.store.list_documents()

    def get(self, document_id: str) -> tuple[dict, dict]:
        """读取文档元数据和最新版本。"""
        return self.store.get_document(document_id)

    def get_version(self, version_id: str) -> dict:
        """读取指定文档版本。"""
        return self.store.get_document_version(version_id)

    def ingest(self, document_id: str, version_id: str = "") -> IngestResult:
        """把指定版本或最新版本写入 RAG。"""
        if self.rag is None:
            raise RuntimeError("RAG is not available")
        document, latest = self.get(document_id)
        version = self.get_version(version_id) if version_id else latest
        if version["document_id"] != document_id:
            raise ValueError("version does not belong to document")
        return self.rag.ingest(version["content_md"], {
            "document_id": document_id, "version_id": version["id"],
            "section": version.get("summary", ""), "user_id": document.get("created_by", ""),
            "page_offsets": (version.get("metadata") or {}).get("page_offsets", []),
        })
