"""RAG 摄取与检索：父子分块、用户隔离、可开关改写与精排。"""

from __future__ import annotations

import bisect
import hashlib
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable

from app.services.rag_stages import Candidate, QueryRewriter, Reranker


@dataclass
class Chunk:
    """保存检索分块的编号、正文和在文档中的起始偏移。"""
    id: int
    content: str
    start: int = 0


@dataclass
class SearchResult:
    """保存命中的分块、相似度和可回溯来源。"""
    chunk: Chunk
    similarity: float
    source: dict = field(default_factory=dict)


@dataclass
class IngestResult:
    """汇总一次文档摄取的分块统计。"""
    chunk_count: int
    parent_count: int
    indexed_count: int
    doc_hash: str
    chunk_preview: list[Chunk]

    def to_dict(self) -> dict:
        """转换为可序列化字典。"""
        return asdict(self)


class TextSplitter:
    """按字符窗口切分文本，相邻块保留重叠内容以减少边界信息丢失。"""
    def __init__(self, size: int = 200, overlap: int = 50) -> None:
        """设置分块大小和相邻重叠长度。"""
        if size <= 0 or overlap < 0 or overlap >= size:
            raise ValueError("chunk size must be positive and overlap smaller than size")
        self.size = size
        self.overlap = overlap

    def split(self, text: str) -> list[Chunk]:
        """按滑动字符窗口切分非空文本，并记录绝对起始偏移。"""
        text = text.strip()
        if not text:
            return []
        chunks: list[Chunk] = []
        start = 0
        while start < len(text):
            end = min(start + self.size, len(text))
            content = text[start:end]
            if content.strip():
                chunks.append(Chunk(len(chunks), content, start))
            if end == len(text):
                break
            start = end - self.overlap
        return chunks


@dataclass
class _IndexedChunk:
    """保存分块及其父块、文档来源和页码。"""
    doc_hash: str
    chunk: Chunk
    parent: str
    document_id: str = ""
    version_id: str = ""
    section: str = ""
    user_id: str = ""
    page: int = 1


class RAGEngine:
    """维护父子分块并统一查询本地、Elasticsearch 和 Milvus 结果。"""
    def __init__(
        self,
        chunk_size: int = 200,
        chunk_overlap: int = 50,
        top_k: int = 3,
        generate: Callable[[str, str], str] | None = None,
        store=None,
        hybrid=None,
        rewriter: QueryRewriter | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        """初始化本地索引，并从持久化层恢复分块。"""
        # 子块用于检索，父块用于回填上下文，避免只把零散句子交给模型。
        self.child_splitter = TextSplitter(chunk_size, min(chunk_overlap, chunk_size - 1))
        parent_size = max(600, chunk_size * 4)
        self.parent_splitter = TextSplitter(parent_size, min(chunk_overlap * 2, parent_size - 1))
        self.top_k = top_k
        self.generate = generate
        self.store = store
        self.hybrid = hybrid
        self.rewriter = rewriter
        self.reranker = reranker
        self._chunks: list[_IndexedChunk] = []
        if self.store:
            for row in self.store.load_rag_chunks():
                self._chunks.append(_IndexedChunk(
                    str(row["doc_hash"]), Chunk(int(row["chunk_idx"]), str(row["content"]), int(row.get("start_offset") or 0)),
                    str(row.get("parent_content") or row["content"]),
                    str(row.get("document_id") or ""), str(row.get("version_id") or ""),
                    str(row.get("section") or ""),
                    str(row.get("user_id") or ""),
                    int(row.get("page") or 1),
                ))

    @property
    def loaded(self) -> bool:
        """判断知识库是否已有分块。"""
        return bool(self._chunks)

    @property
    def mode(self) -> str:
        """返回当前检索模式，外部索引可用时标注混合检索。"""
        return "hybrid" if self.hybrid else "local"

    def chunks(self, user_id: str | None = None) -> list[dict]:
        """按用户返回本地索引中的分块摘要。"""
        return [asdict(row.chunk) | {"page": row.page} for row in self._chunks
                if user_id is None or row.user_id == str(user_id)]

    def ingest(self, document: str, metadata: dict | None = None) -> IngestResult:
        """幂等摄取文档；相同内容使用同一个 doc_hash 并覆盖旧分块。"""
        metadata = metadata or {}
        owner = str(metadata.get("user_id") or "")
        identity = f"{owner}:{metadata.get('document_id', '')}:{metadata.get('version_id', '')}:{document}" if owner else document
        doc_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        self._chunks = [row for row in self._chunks if row.doc_hash != doc_hash]
        page_offsets = [int(value) for value in (metadata.get("page_offsets") or []) if int(value) > 0]
        parents = self.parent_splitter.split(document)
        added: list[Chunk] = []
        for parent in parents:
            for child in self.child_splitter.split(parent.content):
                chunk = Chunk(len(added), child.content, parent.start + child.start)
                added.append(chunk)
                self._chunks.append(_IndexedChunk(
                    doc_hash, chunk, parent.content,
                    str(metadata.get("document_id", "")),
                    str(metadata.get("version_id", "")),
                    str(metadata.get("section", "")),
                    owner,
                    _page_for(chunk.start, page_offsets),
                ))
        rows = [
            {"chunk_idx": row.chunk.id, "content": row.chunk.content, "parent_content": row.parent,
             "document_id": row.document_id, "version_id": row.version_id, "section": row.section,
             "user_id": row.user_id, "page": row.page, "start_offset": row.chunk.start}
            for row in self._chunks if row.doc_hash == doc_hash
        ]
        if self.store:
            self.store.replace_rag_document(doc_hash, rows)
        if self.hybrid:
            self.hybrid.index(doc_hash, rows)
        return IngestResult(len(added), len(parents), len(added), doc_hash, added[:5])

    def delete(self, doc_hash: str, user_id: str | None = None) -> None:
        """从本地、持久化层和外部索引删除文档。"""
        if user_id is not None and not any(row.doc_hash == doc_hash and row.user_id == str(user_id) for row in self._chunks):
            raise PermissionError("document does not belong to user")
        self._chunks = [row for row in self._chunks if row.doc_hash != doc_hash]
        if self.store:
            self.store.delete_rag_document(doc_hash)
        if self.hybrid:
            self.hybrid.delete(doc_hash)

    def query(self, question: str, user_id: str | None = None, trace_out: dict | None = None) -> tuple[str, list[SearchResult]]:
        """同步检索：只做召回与本地排序，保持无模型环境可用。"""
        if not self._chunks and not self.hybrid:
            return "知识库为空，请先上传文档。", []
        return self._finish(question, self._retrieve(question, user_id, self.top_k), trace_out)

    async def aquery(
        self,
        question: str,
        user_id: str | None = None,
        history: list[dict] | None = None,
        rewrite: bool = False,
        rerank: bool = False,
        trace_out: dict | None = None,
    ) -> tuple[str, list[SearchResult]]:
        """异步检索：按开关执行历史改写、候选扩大和精排。"""
        queries = [question]
        if rewrite and self.rewriter is not None:
            queries = await self.rewriter.expand_async(question, history)
        pool: list[SearchResult] = []
        for query in queries:
            pool.extend(self._retrieve(query, user_id, max(self.top_k * 4, self.top_k)))
        deduped: list[SearchResult] = []
        seen: set[str] = set()
        for result in pool:
            key = result.chunk.content
            if key not in seen:
                deduped.append(result)
                seen.add(key)
        stage = "none"
        if rerank and self.reranker is not None and deduped:
            candidates = [
                Candidate(result.source.get("chunk_id", ""), result.chunk.content, result.similarity, result.source)
                for result in deduped
            ]
            ordered, stage = await self.reranker.rerank(question, candidates, self.top_k)
            deduped = [SearchResult(Chunk(0, item.content), item.score, item.source) for item in ordered]
        else:
            deduped = deduped[: self.top_k]
        if trace_out is not None:
            trace_out.update({"queries": queries, "candidate_count": len(pool), "rerank_stage": stage})
        return self._finish(question, deduped, trace_out)

    def _retrieve(self, question: str, user_id: str | None, limit: int) -> list[SearchResult]:
        """执行一次本地召回并融合外部索引结果。"""
        if not self._chunks and not self.hybrid:
            return []
        terms = _terms(question)
        scored: list[tuple[float, _IndexedChunk]] = []
        for row in self._chunks:
            if user_id is not None and row.user_id != str(user_id):
                continue
            score = _similarity(terms, _terms(row.chunk.content))
            if score > 0:
                scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        results: list[SearchResult] = []
        if self.hybrid:
            if user_id is not None:
                external = self.hybrid.search(question, limit, user_id=user_id)
            else:
                external = self.hybrid.search(question, limit)
            for row in external:
                if user_id is not None and str(row.get("user_id") or "") != str(user_id):
                    continue
                try:
                    chunk_id = int(row["id"])
                except (TypeError, ValueError):
                    chunk_id = int(hashlib.sha256(str(row["id"]).encode()).hexdigest()[:12], 16)
                results.append(SearchResult(
                    Chunk(chunk_id, str(row["content"])), float(row["score"]),
                    {"chunk_id": f"{row.get('doc_hash', 'external')}:{row.get('chunk_idx', row['id'])}",
                     "document_id": str(row.get("document_id") or ""),
                     "version_id": str(row.get("version_id") or ""),
                     "section": str(row.get("section") or ""),
                     "page": int(row.get("page") or 1)},
                ))
        # 外部服务不可用时，本地相似度结果仍能独立完成查询。
        results.extend([
            SearchResult(
                Chunk(row.chunk.id, row.parent or row.chunk.content, row.chunk.start), score,
                {"chunk_id": f"{row.doc_hash}:{row.chunk.id}", "document_id": row.document_id,
                 "version_id": row.version_id, "section": row.section, "page": row.page},
            )
            for score, row in scored[:limit]
        ])
        unique: list[SearchResult] = []
        seen: set[str] = set()
        for result in sorted(results, key=lambda item: item.similarity, reverse=True):
            if result.chunk.content not in seen:
                unique.append(result)
                seen.add(result.chunk.content)
            if len(unique) >= limit:
                break
        return unique

    def _finish(self, question: str, results: list[SearchResult], trace_out: dict | None) -> tuple[str, list[SearchResult]]:
        """把最终候选组装成上下文，并按需调用同步生成函数。"""
        if trace_out is not None:
            trace_out.setdefault("queries", [question])
            trace_out.setdefault("candidate_count", len(results))
            trace_out.setdefault("rerank_stage", "none")
        if not results:
            return "知识库中未找到相关内容。", []
        context = "\n\n".join(dict.fromkeys(result.chunk.content for result in results))
        if self.generate:
            answer = self.generate("请严格根据知识库上下文回答。", f"上下文：\n{context}\n\n问题：{question}")
        else:
            answer = context
        return answer, results


def _page_for(start: int, page_offsets: list[int]) -> int:
    """根据文档累计页偏移估算分块所在页码。"""
    if not page_offsets:
        return 1
    return min(len(page_offsets), bisect.bisect_right(page_offsets, start) + 1)


def _terms(text: str) -> set[str]:
    """提取拉丁词、汉字和中文双字词。"""
    latin = re.findall(r"[A-Za-z0-9_]+", text.lower())
    chinese = re.findall(r"[\u4e00-\u9fff]", text)
    bigrams = ["".join(chinese[index:index + 2]) for index in range(max(0, len(chinese) - 1))]
    return set(latin + chinese + bigrams)


def _similarity(left: set[str], right: set[str]) -> float:
    """计算两个词项集合的归一化重合度。"""
    if not left or not right:
        return 0.0
    common = len(left & right)
    return common / math.sqrt(len(left) * len(right))


def serialize_results(results: Iterable[SearchResult]) -> list[dict]:
    """把检索结果转换为接口可序列化结构。"""
    return [asdict(result) for result in results]
