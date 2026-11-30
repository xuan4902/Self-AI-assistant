"""RAG ingestion and retrieval with an always-available local index."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass
from typing import Callable, Iterable


@dataclass
class Chunk:
    id: int
    content: str


@dataclass
class SearchResult:
    chunk: Chunk
    similarity: float


@dataclass
class IngestResult:
    chunk_count: int
    parent_count: int
    indexed_count: int
    doc_hash: str
    chunk_preview: list[Chunk]

    def to_dict(self) -> dict:
        return asdict(self)


class TextSplitter:
    def __init__(self, size: int = 200, overlap: int = 50) -> None:
        if size <= 0 or overlap < 0 or overlap >= size:
            raise ValueError("chunk size must be positive and overlap smaller than size")
        self.size = size
        self.overlap = overlap

    def split(self, text: str) -> list[Chunk]:
        text = text.strip()
        if not text:
            return []
        chunks: list[Chunk] = []
        start = 0
        while start < len(text):
            end = min(start + self.size, len(text))
            content = text[start:end]
            if content.strip():
                chunks.append(Chunk(len(chunks), content))
            if end == len(text):
                break
            start = end - self.overlap
        return chunks


@dataclass
class _IndexedChunk:
    doc_hash: str
    chunk: Chunk
    parent: str
    document_id: str = ""
    version_id: str = ""
    section: str = ""


class RAGEngine:
    def __init__(
        self,
        chunk_size: int = 200,
        chunk_overlap: int = 50,
        top_k: int = 3,
        generate: Callable[[str, str], str] | None = None,
        store=None,
        hybrid=None,
    ) -> None:
        self.child_splitter = TextSplitter(chunk_size, min(chunk_overlap, chunk_size - 1))
        parent_size = max(600, chunk_size * 4)
        self.parent_splitter = TextSplitter(parent_size, min(chunk_overlap * 2, parent_size - 1))
        self.top_k = top_k
        self.generate = generate
        self.store = store
        self.hybrid = hybrid
        self._chunks: list[_IndexedChunk] = []
        if self.store:
            for row in self.store.load_rag_chunks():
                self._chunks.append(_IndexedChunk(
                    str(row["doc_hash"]), Chunk(int(row["chunk_idx"]), str(row["content"])),
                    str(row.get("parent_content") or row["content"]),
                    str(row.get("document_id") or ""), str(row.get("version_id") or ""),
                    str(row.get("section") or ""),
                ))

    @property
    def loaded(self) -> bool:
        return bool(self._chunks)

    @property
    def mode(self) -> str:
        return "local"

    def chunks(self) -> list[dict]:
        return [asdict(row.chunk) for row in self._chunks]

    def ingest(self, document: str, metadata: dict | None = None) -> IngestResult:
        metadata = metadata or {}
        doc_hash = hashlib.sha256(document.encode("utf-8")).hexdigest()[:16]
        self._chunks = [row for row in self._chunks if row.doc_hash != doc_hash]
        parents = self.parent_splitter.split(document)
        added: list[Chunk] = []
        for parent in parents:
            for child in self.child_splitter.split(parent.content):
                chunk = Chunk(len(added), child.content)
                added.append(chunk)
                self._chunks.append(_IndexedChunk(
                    doc_hash, chunk, parent.content,
                    str(metadata.get("document_id", "")),
                    str(metadata.get("version_id", "")),
                    str(metadata.get("section", "")),
                ))
        rows = [
            {"chunk_idx": row.chunk.id, "content": row.chunk.content, "parent_content": row.parent,
             "document_id": row.document_id, "version_id": row.version_id, "section": row.section}
            for row in self._chunks if row.doc_hash == doc_hash
        ]
        if self.store:
            self.store.replace_rag_document(doc_hash, rows)
        if self.hybrid:
            self.hybrid.index(doc_hash, rows)
        return IngestResult(len(added), len(parents), len(added), doc_hash, added[:5])

    def delete(self, doc_hash: str) -> None:
        self._chunks = [row for row in self._chunks if row.doc_hash != doc_hash]
        if self.store:
            self.store.delete_rag_document(doc_hash)
        if self.hybrid:
            self.hybrid.delete(doc_hash)

    def query(self, question: str) -> tuple[str, list[SearchResult]]:
        if not self._chunks:
            return "知识库为空，请先上传文档。", []
        terms = _terms(question)
        scored: list[tuple[float, _IndexedChunk]] = []
        for row in self._chunks:
            score = _similarity(terms, _terms(row.chunk.content))
            if score > 0:
                scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        results: list[SearchResult] = []
        if self.hybrid:
            for row in self.hybrid.search(question, self.top_k):
                try:
                    chunk_id = int(row["id"])
                except (TypeError, ValueError):
                    chunk_id = int(hashlib.sha256(str(row["id"]).encode()).hexdigest()[:12], 16)
                results.append(SearchResult(Chunk(chunk_id, str(row["content"])), float(row["score"])))
        results.extend([
            SearchResult(Chunk(row.chunk.id, row.parent or row.chunk.content), score)
            for score, row in scored[: self.top_k]
        ])
        unique: list[SearchResult] = []
        seen = set()
        for result in sorted(results, key=lambda item: item.similarity, reverse=True):
            if result.chunk.content not in seen:
                unique.append(result)
                seen.add(result.chunk.content)
            if len(unique) >= self.top_k:
                break
        results = unique
        if not results:
            return "知识库中未找到相关内容。", []
        context = "\n\n".join(dict.fromkeys(result.chunk.content for result in results))
        if self.generate:
            answer = self.generate("请严格根据知识库上下文回答。", f"上下文：\n{context}\n\n问题：{question}")
        else:
            answer = context
        return answer, results


def _terms(text: str) -> set[str]:
    latin = re.findall(r"[A-Za-z0-9_]+", text.lower())
    chinese = re.findall(r"[\u4e00-\u9fff]", text)
    bigrams = ["".join(chinese[index:index + 2]) for index in range(max(0, len(chinese) - 1))]
    return set(latin + chinese + bigrams)


def _similarity(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    common = len(left & right)
    return common / math.sqrt(len(left) * len(right))


def serialize_results(results: Iterable[SearchResult]) -> list[dict]:
    return [asdict(result) for result in results]
