"""混合检索适配器：Elasticsearch 负责 BM25，Milvus 负责语义召回。"""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)


class EmbeddingDimensionError(ValueError):
    """embedding 实际维度与 Milvus 集合维度不一致。"""


class EmbeddingClient:
    """统一封装远程 OpenAI 兼容向量接口和本地 ONNX 模型。"""

    def __init__(self, api_url: str = "", api_key: str = "", model: str = "",
                 provider: str = "", local_model: str = "", dimension: int = 0) -> None:
        """按 provider 决定走本地模型还是远程接口；本地模型延迟加载。"""
        self.api_url, self.api_key, self.model = api_url, api_key, model
        self.provider = (provider or ("remote" if api_url else "local")).strip().lower()
        self.local_model = local_model
        self.declared_dimension = int(dimension or 0)
        self._local = None
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        """本地模式检查模型目录；远程模式要求地址、密钥和模型名齐全。"""
        if self.provider == "local":
            return bool(self.local_model) and (Path(self.local_model) / "model.onnx").exists()
        return bool(self.api_url and self.api_key and self.api_key != "." and self.model)

    @property
    def dimension(self) -> int:
        """返回实际模型维度；本地模型首次调用时探测。"""
        if self.provider == "local":
            return self._ensure_local().dimension
        return self.declared_dimension

    def _ensure_local(self):
        """延迟加载本地模型，避免未启用向量检索时占用内存。"""
        if self._local is None:
            with self._lock:
                if self._local is None:
                    from app.services.embedding import LocalOnnxEmbedder

                    self._local = LocalOnnxEmbedder(self.local_model)
        return self._local

    def embed(self, text: str) -> list[float]:
        """单条文本向量；未配置时返回空列表。"""
        return self.embed_many([text])[0] if self.available else []

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        """批量向量化；本地模式按批大小切分，避免一次占用过多内存。"""
        if not texts:
            return []
        if not self.available:
            return [[] for _ in texts]
        if self.provider == "local":
            model, batch_size = self._ensure_local(), 32
            vectors: list[list[float]] = []
            for start in range(0, len(texts), batch_size):
                vectors.extend(model.embed_many(texts[start:start + batch_size]))
            if len(vectors) != len(texts):
                raise ValueError(f"embedding count mismatch: {len(vectors)} != {len(texts)}")
            return vectors
        response = httpx.post(
            self.api_url, headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": texts}, timeout=60,
        )
        response.raise_for_status()
        payload = response.json()["data"]
        ordered = sorted(payload, key=lambda item: int(item.get("index", 0)))
        vectors = [[float(value) for value in item["embedding"]] for item in ordered]
        if len(vectors) != len(texts):
            raise ValueError(f"embedding response count mismatch: {len(vectors)} != {len(texts)}")
        return vectors


class HybridIndex:
    """独立管理两类索引，任一后端故障都不阻断另一条检索链路。"""
    def __init__(self, elastic=None, milvus=None, embedding: EmbeddingClient | None = None,
                 dimension: int = 512, rrf_k: int = 60, probe_dimension: bool = True) -> None:
        """绑定检索后端，并按需创建索引集合。"""
        self.elastic, self.milvus, self.embedding, self.dimension = elastic, milvus, embedding, dimension
        self.rrf_k = max(1, int(rrf_k))
        self.vector_ready = False
        if self.elastic and not self.elastic.indices.exists(index="rag_chunks"):
            self.elastic.indices.create(index="rag_chunks", settings={"number_of_replicas": 0}, mappings={"properties": {
                "doc_hash": {"type": "keyword"}, "chunk_idx": {"type": "integer"},
                "content": {"type": "text"}, "parent_content": {"type": "text", "index": False},
                "document_id": {"type": "keyword"}, "version_id": {"type": "keyword"},
                "user_id": {"type": "keyword"}, "page": {"type": "integer"},
                "start_offset": {"type": "integer"},
            }})
        if self.milvus and self.embedding and self.embedding.available:
            self._ensure_vector_collection(probe_dimension)
        elif self.milvus:
            logger.warning("Milvus 已连接但未配置 embedding，向量检索不会启用")

    def _ensure_vector_collection(self, probe_dimension: bool) -> None:
        """创建集合前先探测 embedding 维度；不匹配直接失败，避免静默丢向量。"""
        embedding = self.embedding
        if embedding is None:
            return
        if probe_dimension:
            probe = embedding.embed("dimension-probe")
            if len(probe) != self.dimension:
                raise EmbeddingDimensionError(
                    f"embedding dimension {len(probe)} != configured rag_milvus_dim {self.dimension}"
                )
        index_params = self.milvus.prepare_index_params()
        index_params.add_index(field_name="vector", index_type="AUTOINDEX", metric_type="COSINE")
        if not self.milvus.has_collection("rag_chunks"):
            # MilvusClient 的 fast-create 不会给 VARCHAR 主键补 max_length，显式 schema 才稳定。
            from pymilvus import CollectionSchema, DataType, FieldSchema
            schema = CollectionSchema(
                [
                    FieldSchema("id", DataType.VARCHAR, is_primary=True, max_length=128),
                    FieldSchema("vector", DataType.FLOAT_VECTOR, dim=self.dimension),
                ],
                enable_dynamic_field=True,
            )
            self.milvus.create_collection(
                collection_name="rag_chunks", schema=schema, index_params=index_params,
            )
        elif not self.milvus.list_indexes("rag_chunks"):
            # 上次创建在索引阶段中断时集合已存在，这里补索引而不是让检索永久失败。
            self.milvus.create_index("rag_chunks", index_params)
        self.vector_ready = True

    @classmethod
    def connect(cls, settings) -> "HybridIndex | None":
        """探测已配置后端，只保留实际可连接的客户端。"""
        elastic = milvus = None
        es_cfg = _section(settings, "elasticsearch")
        try:
            from elasticsearch import Elasticsearch
            addresses = es_cfg.get("addresses") or []
            if addresses:
                candidate = Elasticsearch(addresses, basic_auth=(es_cfg.get("username", ""), es_cfg.get("password", "")), request_timeout=2)
                if candidate.ping():
                    elastic = candidate
        except Exception:
            logger.warning("Elasticsearch 连接失败", exc_info=True)
        milvus_cfg = _section(settings, "milvus")
        try:
            from pymilvus import MilvusClient
            candidate = MilvusClient(uri=f"http://{milvus_cfg.get('host', 'localhost')}:{milvus_cfg.get('port', 19530)}", timeout=2)
            candidate.list_collections()
            milvus = candidate
        except Exception:
            logger.warning("Milvus 连接失败", exc_info=True)
        if not elastic and not milvus:
            return None
        embedding_cfg = _section(settings, "embedding")
        embedding = EmbeddingClient(
            str(embedding_cfg.get("api_url", "")), str(embedding_cfg.get("api_key", "")),
            str(embedding_cfg.get("model", "")),
            provider=str(embedding_cfg.get("provider", "")),
            local_model=str(embedding_cfg.get("local_model", "")),
            dimension=int(embedding_cfg.get("dim", 0) or 0),
        )
        rag_cfg = _section(settings, "rag")
        dimension = int(rag_cfg.get("rag_milvus_dim", 512))
        rrf_k = int(rag_cfg.get("rrf_constant_k", 60))
        try:
            return cls(elastic, milvus, embedding, dimension, rrf_k)
        except EmbeddingDimensionError:
            # 维度错误是配置错误，必须让启动失败，而不是静默退化成 BM25。
            raise
        except Exception:
            logger.exception("混合索引初始化失败，保留已连接的关键词索引")
            return cls(elastic=elastic, rrf_k=rrf_k)

    @property
    def status(self) -> dict[str, str]:
        """返回后端连接状态和向量可用性，避免把 connected 当成可用。"""
        return {
            "elasticsearch": "connected" if self.elastic else "disconnected",
            "milvus": "connected" if self.milvus else "disconnected",
            "vector": "ready" if self.vector_ready else "unavailable",
        }

    def index(self, doc_hash: str, rows: list[dict]) -> None:
        """将同一批分块写入关键词索引和向量索引；任一失败向上抛出供 outbox 重试。"""
        if not rows:
            return
        errors: list[str] = []
        for row in rows:
            identifier = hashlib.sha256(f"{doc_hash}:{row['chunk_idx']}".encode()).hexdigest()
            payload = dict(row, doc_hash=doc_hash)
            if self.elastic:
                try:
                    self.elastic.index(index="rag_chunks", id=identifier, document=payload, refresh=False)
                except Exception as error:
                    errors.append(f"elasticsearch: {error}")
        if self.milvus and self.vector_ready:
            try:
                embedding = self.embedding
                if embedding is None:
                    raise RuntimeError("embedding client is not configured")
                vectors = embedding.embed_many([str(row["content"]) for row in rows])
                points = []
                for row, vector in zip(rows, vectors):
                    if len(vector) != self.dimension:
                        raise EmbeddingDimensionError(
                            f"embedding dimension {len(vector)} != configured {self.dimension}"
                        )
                    identifier = hashlib.sha256(f"{doc_hash}:{row['chunk_idx']}".encode()).hexdigest()
                    points.append(dict(row, doc_hash=doc_hash, id=identifier, vector=vector))
                if points:
                    self.milvus.upsert(collection_name="rag_chunks", data=points)
            except Exception as error:
                errors.append(f"milvus: {error}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def search(self, query: str, top_k: int, user_id: str | None = None) -> list[dict]:
        """分别召回候选，再用倒数排名融合合并不同评分尺度。"""
        channels = self.search_channels(query, top_k, user_id)
        return self.fuse(channels, top_k)

    def search_channels(self, query: str, top_k: int, user_id: str | None = None) -> list[list[dict]]:
        """返回每个后端的原始排名列表，供上层统一做 RRF，避免尺度混排。"""
        ranked: list[list[dict]] = []
        if self.elastic:
            try:
                search_query: dict = {"match": {"content": query}}
                if user_id is not None:
                    search_query = {"bool": {"must": [search_query], "filter": [{"term": {"user_id": str(user_id)}}]}}
                response = self.elastic.search(index="rag_chunks", size=top_k * 2, query=search_query)
                ranked.append([{
                    "id": hit["_id"],
                    "content": hit["_source"].get("parent_content") or hit["_source"]["content"],
                    **{key: hit["_source"].get(key, "") for key in
                       ("doc_hash", "chunk_idx", "document_id", "version_id", "section", "user_id", "page", "start_offset")},
                } for hit in response["hits"]["hits"]])
            except Exception:
                logger.warning("Elasticsearch 检索失败，继续使用其他通道", exc_info=True)
        if self.milvus and self.vector_ready:
            try:
                embedding = self.embedding
                if embedding is None:
                    raise RuntimeError("embedding client is not configured")
                vector = embedding.embed(query)
                expression = "" if user_id is None else f'user_id == "{str(user_id).replace(chr(34), "")}"'
                hits = self.milvus.search("rag_chunks", [vector], limit=top_k * 2,
                                          filter=expression,
                                          output_fields=["content", "parent_content", "doc_hash", "chunk_idx",
                                                         "document_id", "version_id", "section", "user_id",
                                                         "page", "start_offset"])[0]
                ranked.append([{
                    "id": hit["id"],
                    "content": hit.get("entity", {}).get("parent_content") or hit.get("entity", {}).get("content", ""),
                    **{key: hit.get("entity", {}).get(key, "") for key in
                       ("doc_hash", "chunk_idx", "document_id", "version_id", "section", "user_id", "page", "start_offset")},
                } for hit in hits])
            except Exception:
                logger.warning("Milvus 检索失败，继续使用其他通道", exc_info=True)
        return ranked

    def fuse(self, channels: list[list[dict]], top_k: int) -> list[dict]:
        """对多通道排名做 RRF；只在排名层融合，不比较后端原始分数。"""
        scores: dict[str, dict] = {}
        for source in channels:
            for rank, item in enumerate(source):
                key = f"{item.get('doc_hash', '')}:{item.get('chunk_idx', item.get('id', ''))}"
                if not key or key == ":":
                    continue
                entry = scores.setdefault(key, {**item, "score": 0.0})
                entry["score"] += 1.0 / (self.rrf_k + rank + 1)
        return sorted(scores.values(), key=lambda item: item["score"], reverse=True)[:top_k]

    def delete(self, doc_hash: str) -> None:
        """从可用后端删除指定文档的索引；失败向上抛出供重试。"""
        errors: list[str] = []
        if self.elastic:
            try:
                self.elastic.delete_by_query(index="rag_chunks", query={"term": {"doc_hash": doc_hash}}, refresh=True)
            except Exception as error:
                errors.append(f"elasticsearch: {error}")
        if self.milvus:
            try:
                self.milvus.delete(collection_name="rag_chunks", filter=f'doc_hash == "{doc_hash}"')
            except Exception as error:
                errors.append(f"milvus: {error}")
        if errors:
            raise RuntimeError("; ".join(errors))


def _section(settings, name: str) -> dict:
    """读取字典形式的配置段，并兼容 Pydantic 子模型。"""
    value = getattr(settings, name, {})
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value if isinstance(value, dict) else {}
