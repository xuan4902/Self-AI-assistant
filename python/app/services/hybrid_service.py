"""混合检索适配器：Elasticsearch 负责 BM25，Milvus 负责语义召回。"""

from __future__ import annotations

import hashlib

import httpx


class EmbeddingClient:
    """调用 OpenAI 兼容的向量接口；配置不完整时返回空向量。"""
    def __init__(self, api_url: str, api_key: str, model: str) -> None:
        """保存向量接口地址、密钥和模型名。"""
        self.api_url, self.api_key, self.model = api_url, api_key, model

    @property
    def available(self) -> bool:
        """判断向量服务配置是否可用。"""
        return bool(self.api_url and self.api_key and self.api_key != "." and self.model)

    def embed(self, text: str) -> list[float]:
        """请求文本向量；未配置服务时返回空列表。"""
        if not self.available:
            return []
        response = httpx.post(
            self.api_url, headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": text}, timeout=30,
        )
        response.raise_for_status()
        return [float(value) for value in response.json()["data"][0]["embedding"]]


class HybridIndex:
    """独立管理两类索引，任一后端故障都不阻断另一条检索链路。"""
    def __init__(self, elastic=None, milvus=None, embedding: EmbeddingClient | None = None, dimension: int = 2048) -> None:
        """绑定检索后端，并按需创建索引集合。"""
        self.elastic, self.milvus, self.embedding, self.dimension = elastic, milvus, embedding, dimension
        if self.elastic and not self.elastic.indices.exists(index="rag_chunks"):
            self.elastic.indices.create(index="rag_chunks", settings={"number_of_replicas": 0}, mappings={"properties": {
                "doc_hash": {"type": "keyword"}, "chunk_idx": {"type": "integer"},
                "content": {"type": "text"}, "parent_content": {"type": "text", "index": False},
                "document_id": {"type": "keyword"}, "version_id": {"type": "keyword"},
                "user_id": {"type": "keyword"},
            }})
        if self.milvus and self.embedding and self.embedding.available and not self.milvus.has_collection("rag_chunks"):
            self.milvus.create_collection(
                collection_name="rag_chunks", dimension=dimension, primary_field_name="id",
                id_type="string", vector_field_name="vector", enable_dynamic_field=True,
            )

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
            pass
        milvus_cfg = _section(settings, "milvus")
        try:
            from pymilvus import MilvusClient
            candidate = MilvusClient(uri=f"http://{milvus_cfg.get('host', 'localhost')}:{milvus_cfg.get('port', 19530)}", timeout=2)
            candidate.list_collections()
            milvus = candidate
        except Exception:
            pass
        if not elastic and not milvus:
            return None
        embedding_cfg = _section(settings, "embedding")
        embedding = EmbeddingClient(str(embedding_cfg.get("api_url", "")), str(embedding_cfg.get("api_key", "")), str(embedding_cfg.get("model", "")))
        dimension = int(_section(settings, "rag").get("rag_milvus_dim", 2048))
        try:
            return cls(elastic, milvus, embedding, dimension)
        except Exception:
            return cls(elastic=elastic)

    @property
    def status(self) -> dict[str, str]:
        """返回两个检索后端的连接状态。"""
        return {"elasticsearch": "connected" if self.elastic else "disconnected", "milvus": "connected" if self.milvus else "disconnected"}

    def index(self, doc_hash: str, rows: list[dict]) -> None:
        """将同一批分块分别写入关键词索引和向量索引。"""
        vectors = []
        for row in rows:
            identifier = hashlib.sha256(f"{doc_hash}:{row['chunk_idx']}".encode()).hexdigest()
            payload = dict(row, doc_hash=doc_hash)
            if self.elastic:
                try:
                    self.elastic.index(index="rag_chunks", id=identifier, document=payload, refresh=False)
                except Exception:
                    pass
            if self.milvus and self.embedding and self.embedding.available:
                try:
                    vector = self.embedding.embed(row["content"])
                    if len(vector) == self.dimension:
                        vectors.append(dict(payload, id=identifier, vector=vector))
                except Exception:
                    pass
        if vectors:
            try:
                self.milvus.upsert(collection_name="rag_chunks", data=vectors)
            except Exception:
                pass

    def search(self, query: str, top_k: int, user_id: str | None = None) -> list[dict]:
        """分别召回候选，再用倒数排名融合合并不同评分尺度。"""
        ranked: list[list[dict]] = []
        if self.elastic:
            try:
                search_query = {"match": {"content": query}}
                if user_id is not None:
                    search_query = {"bool": {"must": [search_query], "filter": [{"term": {"user_id": str(user_id)}}]}}
                response = self.elastic.search(index="rag_chunks", size=top_k * 2, query=search_query)
                ranked.append([{
                    "id": hit["_id"],
                    "content": hit["_source"].get("parent_content") or hit["_source"]["content"],
                    **{key: hit["_source"].get(key, "") for key in ("doc_hash", "chunk_idx", "document_id", "version_id", "section", "user_id")},
                } for hit in response["hits"]["hits"]])
            except Exception:
                pass
        if self.milvus and self.embedding and self.embedding.available:
            try:
                vector = self.embedding.embed(query)
                expression = "" if user_id is None else f'user_id == "{str(user_id).replace(chr(34), "")}"'
                hits = self.milvus.search("rag_chunks", [vector], limit=top_k * 2,
                                          filter=expression,
                                          output_fields=["content", "parent_content", "doc_hash", "chunk_idx", "document_id", "version_id", "section", "user_id"])[0]
                ranked.append([{
                    "id": hit["id"],
                    "content": hit.get("entity", {}).get("parent_content") or hit.get("entity", {}).get("content", ""),
                    **{key: hit.get("entity", {}).get(key, "") for key in ("doc_hash", "chunk_idx", "document_id", "version_id", "section", "user_id")},
                } for hit in hits])
            except Exception:
                pass
        # 两个后端的原始分数不可直接相加，按排名融合更稳定。
        scores: dict[str, dict] = {}
        for source in ranked:
            for rank, item in enumerate(source):
                key = item["content"]
                if not key:
                    continue
                scores.setdefault(key, {**item, "score": 0.0})["score"] += 1.0 / (60 + rank + 1)
        return sorted(scores.values(), key=lambda item: item["score"], reverse=True)[:top_k]

    def delete(self, doc_hash: str) -> None:
        """从可用后端删除指定文档的索引。"""
        if self.elastic:
            try:
                self.elastic.delete_by_query(index="rag_chunks", query={"term": {"doc_hash": doc_hash}}, refresh=True)
            except Exception:
                pass
        if self.milvus:
            try:
                self.milvus.delete(collection_name="rag_chunks", filter=f'doc_hash == "{doc_hash}"')
            except Exception:
                pass


def _section(settings, name: str) -> dict:
    """读取字典形式的配置段，并兼容 Pydantic 子模型。"""
    value = getattr(settings, name, {})
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value if isinstance(value, dict) else {}
