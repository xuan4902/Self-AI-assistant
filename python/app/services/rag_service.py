"""RAG 摄取与检索：父子分块、用户隔离、可开关改写与精排。"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import math
import re
from dataclasses import asdict, dataclass, field
from time import perf_counter
from typing import Callable, Iterable

from app.core.metrics import METRICS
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
        local_fallback_max_chunks: int = 2000,
        min_score: float = 0.03,
        rrf_k: int = 60,
    ) -> None:
        """初始化本地索引；外部索引可用时不再启动全量加载。"""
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
        self.min_score = max(0.0, float(min_score))
        self.rrf_k = max(1, int(rrf_k))
        self.local_fallback_max_chunks = max(1, int(local_fallback_max_chunks))
        self._chunks: list[_IndexedChunk] = []
        self._local_loaded = False

    @property
    def loaded(self) -> bool:
        """判断知识库是否已有分块；只查计数，不把正文拉进内存。"""
        if self._chunks:
            return True
        if self.store and hasattr(self.store, "rag_chunk_count"):
            return self.store.rag_chunk_count() > 0
        return False

    @property
    def mode(self) -> str:
        """返回当前检索模式，外部索引可用时标注混合检索。"""
        return "hybrid" if self.hybrid else "local"

    def chunks(self, user_id: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
        """分页返回分块摘要；生产环境直接查 PostgreSQL，不返回全量。"""
        if self.store and hasattr(self.store, "list_rag_chunks"):
            rows = self.store.list_rag_chunks(user_id, limit=limit, offset=offset)
            return [dict(row) | {"page": int(row.get("page") or 1)} for row in rows]
        selected = [row for row in self._chunks if user_id is None or row.user_id == str(user_id)]
        return [asdict(row.chunk) | {"page": row.page} for row in selected[offset:offset + limit]]

    def _ensure_local(self) -> None:
        """只在外部索引不可用或为空时加载本地降级索引，且不超过内存预算。"""
        if self._local_loaded or not self.store:
            return
        self._local_loaded = True
        if hasattr(self.store, "rag_chunk_count") and self.store.rag_chunk_count() > self.local_fallback_max_chunks:
            return
        for row in self.store.load_rag_chunks():
            self._chunks.append(_IndexedChunk(
                str(row["doc_hash"]), Chunk(int(row["chunk_idx"]), str(row["content"]), int(row.get("start_offset") or 0)),
                str(row.get("parent_content") or row["content"]),
                str(row.get("document_id") or ""), str(row.get("version_id") or ""),
                str(row.get("section") or ""),
                str(row.get("user_id") or ""),
                int(row.get("page") or 1),
            ))

    def ingest(self, document: str, metadata: dict | None = None) -> IngestResult:
        """幂等摄取文档；相同内容使用同一个 doc_hash，新版本先清理旧版本索引。"""
        metadata = metadata or {}
        owner = str(metadata.get("user_id") or "")
        identity = f"{owner}:{metadata.get('document_id', '')}:{metadata.get('version_id', '')}:{document}" if owner else document
        doc_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        previous_hashes = self._previous_version_hashes(owner, str(metadata.get("document_id", "")), doc_hash)
        for old_hash in previous_hashes:
            self._chunks = [row for row in self._chunks if row.doc_hash != old_hash]
            if self.store:
                atomic_delete = getattr(self.store, "delete_rag_document_with_job", None)
                if self.hybrid and callable(atomic_delete):
                    atomic_delete(old_hash, owner)
                else:
                    self.store.delete_rag_document(old_hash)
                    self._delete_external(old_hash, owner)
            else:
                self._delete_external(old_hash, owner)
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
            atomic = getattr(self.store, "replace_rag_document_with_job", None)
            if self.hybrid and callable(atomic):
                atomic(doc_hash, owner, rows)
            else:
                self.store.replace_rag_document(doc_hash, rows)
                if self.hybrid:
                    self._index_external(doc_hash, owner, rows)
        elif self.hybrid:
            self._index_external(doc_hash, owner, rows)
        return IngestResult(len(added), len(parents), len(added), doc_hash, added[:5])

    def _previous_version_hashes(self, user_id: str, document_id: str, current_hash: str) -> set[str]:
        """查同一文档旧版本的分块哈希；没有文档号时按用户和本地索引兜底。"""
        if not document_id:
            return set()
        hashes: set[str] = set()
        if self.store and hasattr(self.store, "rag_hashes_for_document"):
            hashes.update(str(value) for value in self.store.rag_hashes_for_document(document_id, user_id))
        hashes.update(
            row.doc_hash for row in self._chunks
            if row.document_id == document_id and row.user_id == user_id
        )
        hashes.discard(current_hash)
        return hashes

    def _index_external(self, doc_hash: str, user_id: str, rows: list[dict]) -> None:
        """有 PostgreSQL 时写 outbox；没有 outbox 的本地替身直接写，保持兼容。"""
        enqueue = getattr(self.store, "enqueue_rag_job", None) if self.store else None
        if callable(enqueue):
            enqueue(doc_hash, user_id, "index", rows)
        else:
            self.hybrid.index(doc_hash, rows)

    def _delete_external(self, doc_hash: str, user_id: str) -> None:
        """有 PostgreSQL 时删除也走 outbox，避免两个存储状态分叉。"""
        if not self.hybrid:
            return
        enqueue = getattr(self.store, "enqueue_rag_job", None) if self.store else None
        if callable(enqueue):
            enqueue(doc_hash, user_id, "delete", [])
        else:
            self.hybrid.delete(doc_hash)

    def delete(self, doc_hash: str, user_id: str | None = None) -> None:
        """从本地、持久化层和外部索引删除文档。"""
        owner = next((row.user_id for row in self._chunks if row.doc_hash == doc_hash), "")
        if not owner and self.store and hasattr(self.store, "rag_owner"):
            owner = self.store.rag_owner(doc_hash)
        if user_id is not None and owner and owner != str(user_id):
            raise PermissionError("document does not belong to user")
        if user_id is not None and not owner:
            raise PermissionError("document does not belong to user")
        self._chunks = [row for row in self._chunks if row.doc_hash != doc_hash]
        if self.store:
            atomic = getattr(self.store, "delete_rag_document_with_job", None)
            if self.hybrid and callable(atomic):
                atomic(doc_hash, str(user_id or owner))
            else:
                self.store.delete_rag_document(doc_hash)
                self._delete_external(doc_hash, str(user_id or owner))
        elif self.hybrid:
            self._delete_external(doc_hash, str(user_id or owner))

    def query(self, question: str, user_id: str | None = None, trace_out: dict | None = None) -> tuple[str, list[SearchResult]]:
        """同步检索：只做召回与本地排序，保持无模型环境可用。"""
        if not self.loaded and not self.hybrid:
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
        started = perf_counter()
        queries = [question]
        if rewrite and self.rewriter is not None:
            queries = await self.rewriter.expand_async(question, history)
        pool: list[SearchResult] = []
        for query in queries:
            # Elasticsearch/Milvus 客户端是同步的，放到线程池避免阻塞 SSE 事件循环。
            pool.extend(await asyncio.to_thread(
                self._retrieve, query, user_id, max(self.top_k * 4, self.top_k),
            ))
        deduped: list[SearchResult] = []
        seen: set[str] = set()
        for result in sorted(pool, key=lambda item: item.similarity, reverse=True):
            chunk_id = str(result.source.get("chunk_id") or f"{result.source.get('document_id')}:{result.chunk.start}")
            if chunk_id not in seen:
                deduped.append(result)
                seen.add(chunk_id)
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
        if not deduped:
            METRICS.inc("agi_rag_empty_total")
        METRICS.observe("agi_rag_query_latency_ms", (perf_counter() - started) * 1000)
        return self._finish(question, deduped, trace_out)

    def _retrieve(self, question: str, user_id: str | None, limit: int) -> list[SearchResult]:
        """外部索引优先；外部不可用或为空时，才用本地词项索引降级。"""
        if self.hybrid:
            channels = self._external_channels(question, user_id, limit)
            fused = self._fuse_channels(channels, limit)
            if fused:
                return [self._external_result(row) for row in fused]
        self._ensure_local()
        if not self._chunks:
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
        scored = [item for item in scored if item[0] >= self.min_score]
        return [
            SearchResult(
                Chunk(row.chunk.id, row.parent or row.chunk.content, row.chunk.start), score,
                {"chunk_id": f"{row.doc_hash}:{row.chunk.id}", "document_id": row.document_id,
                 "version_id": row.version_id, "section": row.section, "page": row.page,
                 "start_offset": row.chunk.start},
            )
            for score, row in scored[:limit]
        ]

    def _external_channels(self, question: str, user_id: str | None, limit: int) -> list[list[dict]]:
        """优先拿各后端原始排名，在 RAGEngine 层统一 RRF；旧适配器退化为单通道。"""
        channels = getattr(self.hybrid, "search_channels", None)
        if callable(channels):
            try:
                return list(channels(question, limit, user_id=user_id))
            except TypeError:
                return list(channels(question, limit))
        return [self._external_search(question, user_id, limit)]

    def _fuse_channels(self, channels: list[list[dict]], limit: int) -> list[dict]:
        """按 chunk 身份做 RRF，避免把 ES/Milvus 原始分数与本地 0–1 相似度混排。"""
        if not channels:
            return []
        fused: dict[str, dict] = {}
        for channel in channels:
            for rank, row in enumerate(channel or []):
                key = f"{row.get('doc_hash', '')}:{row.get('chunk_idx', row.get('id', ''))}"
                if not key or key == ":":
                    continue
                entry = fused.setdefault(key, {**row, "score": 0.0})
                entry["score"] += 1.0 / (self.rrf_k + rank + 1)
        return sorted(fused.values(), key=lambda item: item["score"], reverse=True)[:limit]

    def _external_search(self, question: str, user_id: str | None, limit: int) -> list[dict]:
        """兼容只接受两个参数的旧适配器；生产 HybridIndex 支持用户过滤。"""
        try:
            return self.hybrid.search(question, limit, user_id=user_id)
        except TypeError:
            return self.hybrid.search(question, limit)

    @staticmethod
    def _external_result(row: dict) -> SearchResult:
        """把 ES/Milvus 统一结果转成 SearchResult，保留页码和偏移。"""
        raw_id = row.get("id")
        try:
            chunk_id = int(str(raw_id))
        except (TypeError, ValueError):
            chunk_id = int(hashlib.sha256(str(raw_id).encode()).hexdigest()[:12], 16)
        page = row.get("page") or 1
        start_offset = row.get("start_offset") or 0
        return SearchResult(
            Chunk(chunk_id, str(row.get("content") or "")),
            float(row.get("score") or 0.0),
            {
                "chunk_id": f"{row.get('doc_hash', 'external')}:{row.get('chunk_idx', raw_id)}",
                "document_id": str(row.get("document_id") or ""),
                "version_id": str(row.get("version_id") or ""),
                "section": str(row.get("section") or ""),
                "page": int(str(page)),
                "start_offset": int(str(start_offset)),
            },
        )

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
