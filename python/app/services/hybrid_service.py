"""Optional Elasticsearch BM25 and Milvus semantic RAG index."""

from __future__ import annotations

import hashlib

import httpx


class EmbeddingClient:
    def __init__(self, api_url: str, api_key: str, model: str) -> None:
        self.api_url, self.api_key, self.model = api_url, api_key, model

    @property
    def available(self) -> bool:
        return bool(self.api_url and self.api_key and self.api_key != "." and self.model)

    def embed(self, text: str) -> list[float]:
        if not self.available:
            return []
        response = httpx.post(
            self.api_url, headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": text}, timeout=30,
        )
        response.raise_for_status()
        return [float(value) for value in response.json()["data"][0]["embedding"]]


class HybridIndex:
    def __init__(self, elastic=None, milvus=None, embedding: EmbeddingClient | None = None, dimension: int = 2048) -> None:
        self.elastic, self.milvus, self.embedding, self.dimension = elastic, milvus, embedding, dimension
        if self.elastic and not self.elastic.indices.exists(index="rag_chunks"):
            self.elastic.indices.create(index="rag_chunks", mappings={"properties": {
                "doc_hash": {"type": "keyword"}, "chunk_idx": {"type": "integer"},
                "content": {"type": "text"}, "parent_content": {"type": "text", "index": False},
                "document_id": {"type": "keyword"}, "version_id": {"type": "keyword"},
            }})
        if self.milvus and self.embedding and self.embedding.available and not self.milvus.has_collection("rag_chunks"):
            self.milvus.create_collection(
                collection_name="rag_chunks", dimension=dimension, primary_field_name="id",
                id_type="string", vector_field_name="vector", enable_dynamic_field=True,
            )

    @classmethod
    def connect(cls, settings) -> "HybridIndex | None":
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
        return {"elasticsearch": "connected" if self.elastic else "disconnected", "milvus": "connected" if self.milvus else "disconnected"}

    def index(self, doc_hash: str, rows: list[dict]) -> None:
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

    def search(self, query: str, top_k: int) -> list[dict]:
        ranked: list[list[dict]] = []
        if self.elastic:
            try:
                response = self.elastic.search(index="rag_chunks", size=top_k * 2, query={"match": {"content": query}})
                ranked.append([{"id": hit["_id"], "content": hit["_source"].get("parent_content") or hit["_source"]["content"]} for hit in response["hits"]["hits"]])
            except Exception:
                pass
        if self.milvus and self.embedding and self.embedding.available:
            try:
                vector = self.embedding.embed(query)
                hits = self.milvus.search("rag_chunks", [vector], limit=top_k * 2, output_fields=["content", "parent_content"])[0]
                ranked.append([{"id": hit["id"], "content": hit.get("entity", {}).get("parent_content") or hit.get("entity", {}).get("content", "")} for hit in hits])
            except Exception:
                pass
        scores: dict[str, dict] = {}
        for source in ranked:
            for rank, item in enumerate(source):
                key = item["content"]
                if not key:
                    continue
                scores.setdefault(key, {**item, "score": 0.0})["score"] += 1.0 / (60 + rank + 1)
        return sorted(scores.values(), key=lambda item: item["score"], reverse=True)[:top_k]

    def delete(self, doc_hash: str) -> None:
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
    value = getattr(settings, name, {})
    return value if isinstance(value, dict) else {}
