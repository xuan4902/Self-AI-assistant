"""Versioned local document library compatible with the Go API shapes."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from app.services.rag_service import IngestResult, RAGEngine


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


class DocumentLibrary:
    def __init__(self, base_dir: Path, rag: RAGEngine | None = None) -> None:
        self.base_dir = Path(base_dir)
        self.rag = rag
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def write(self, request: dict) -> dict:
        title = str(request.get("title", "")).strip()
        content = str(request.get("content_md", "")).strip()
        if not title or not content:
            raise ValueError("title and content_md are required")
        index = self._load_index()
        document_id = str(request.get("document_id", "")).strip()
        created = not document_id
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
            document = next((item for item in index if item["id"] == document_id), None)
            if document is None:
                raise KeyError(f"document not found: {document_id}")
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
        return sorted(self._load_index(), key=lambda item: item["updated_at"], reverse=True)

    def get(self, document_id: str) -> tuple[dict, dict]:
        document = next((item for item in self._load_index() if item["id"] == document_id), None)
        if document is None:
            raise KeyError(f"document not found: {document_id}")
        return dict(document), self.get_version(document["latest_version_id"])

    def get_version(self, version_id: str) -> dict:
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
        if self.rag is None:
            raise RuntimeError("RAG is not available")
        document, latest = self.get(document_id)
        version = self.get_version(version_id) if version_id else latest
        return self.rag.ingest(version["content_md"], {
            "document_id": document_id, "version_id": version["id"],
            "section": version.get("summary", ""),
        })

    def _load_index(self) -> list[dict]:
        path = self.base_dir / "index.json"
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("documents", [])

    def _save_index(self, documents: list[dict]) -> None:
        path = self.base_dir / "index.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps({"documents": documents}, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)


class PostgresDocumentLibrary:
    def __init__(self, store, rag: RAGEngine | None = None) -> None:
        self.store = store
        self.rag = rag

    def write(self, request: dict) -> dict:
        result = self.store.write_document(request)
        if request.get("ingest_to_rag") and self.rag:
            result["ingest"] = self.ingest(result["document"]["id"], result["version"]["id"]).to_dict()
        return result

    def list(self) -> list[dict]:
        return self.store.list_documents()

    def get(self, document_id: str) -> tuple[dict, dict]:
        return self.store.get_document(document_id)

    def get_version(self, version_id: str) -> dict:
        return self.store.get_document_version(version_id)

    def ingest(self, document_id: str, version_id: str = "") -> IngestResult:
        if self.rag is None:
            raise RuntimeError("RAG is not available")
        document, latest = self.get(document_id)
        version = self.get_version(version_id) if version_id else latest
        return self.rag.ingest(version["content_md"], {
            "document_id": document_id, "version_id": version["id"],
            "section": version.get("summary", ""),
        })
