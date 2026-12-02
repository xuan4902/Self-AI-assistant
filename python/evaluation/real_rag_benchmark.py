"""真实 10k 语料 RAG 基准：同一批 chunk 上对比关键词、向量与 RRF 融合。

注意标签来源：gold 的 ground_truth 是“源文章的全部 chunk”，relevance 按 chunk 顺序
赋 3/2/1，不是人工逐 chunk 判定。因此它衡量的是“能否捞回源文章里的 chunk”，
同时报告文章级召回，避免把 chunk 级指标当成人类相关性判断。

使用方法（在 python 目录下）：
    .venv\\Scripts\\python.exe evaluation\\real_rag_benchmark.py
    .venv\\Scripts\\python.exe evaluation\\real_rag_benchmark.py --limit 200   # 冒烟

依赖本机已启动的 Elasticsearch(9200)、Milvus(19530)，以及 python/.models 下的 BGE ONNX。
结果写入 reports/rag_benchmark.json 与 reports/rag_benchmark.md。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from app.services.embedding import LocalOnnxEmbedder  # noqa: E402

CORPUS = ROOT / "test" / "test.txt"
CORPUS_GZ = ROOT / "test" / "test.jsonl.gz"
GOLD = ROOT / "test" / "gold.txt"
MODELS = ROOT / "python" / ".models" / "bge-small-zh-v1.5"
REPORTS = ROOT / "reports"
EVAL_USER = "eval_bench"
DIM = 512


def load_jsonl(path: Path) -> list[dict]:
    """逐行解析 JSONL；.gz 自动解压，空行直接跳过。"""
    rows: list[dict] = []
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def chunk_identifier(row: dict) -> str:
    """把检索结果还原成 gold 使用的 chunk_id。"""
    return f"juejin_{row.get('document_id', '')}_{int(row.get('chunk_idx', 0)):05d}"


def es_client():
    """按本机 Compose 的固定密码连接 Elasticsearch。"""
    from elasticsearch import Elasticsearch
    password = os.getenv("ELASTIC_PASSWORD", "123456")
    client = Elasticsearch(["http://127.0.0.1:9200"], basic_auth=("elastic", password), request_timeout=10)
    if not client.ping():
        raise SystemExit("Elasticsearch 不可用")
    return client


def milvus_client():
    """连接 Milvus；集合不存在时用与生产一致的 schema 创建。"""
    from pymilvus import CollectionSchema, DataType, FieldSchema, MilvusClient
    client = MilvusClient(uri="http://127.0.0.1:19530", timeout=10)
    if not client.has_collection("rag_chunks"):
        schema = CollectionSchema(
            [
                FieldSchema("id", DataType.VARCHAR, is_primary=True, max_length=128),
                FieldSchema("vector", DataType.FLOAT_VECTOR, dim=DIM),
            ],
            enable_dynamic_field=True,
        )
        index_params = client.prepare_index_params()
        index_params.add_index(field_name="vector", index_type="AUTOINDEX", metric_type="COSINE")
        client.create_collection(collection_name="rag_chunks", schema=schema, index_params=index_params)
    elif not client.list_indexes("rag_chunks"):
        index_params = client.prepare_index_params()
        index_params.add_index(field_name="vector", index_type="AUTOINDEX", metric_type="COSINE")
        client.create_index("rag_chunks", index_params)
    client.load_collection("rag_chunks")
    return client


def ensure_es_index(es) -> None:
    """复用生产映射；不存在时创建同样的字段定义。"""
    if es.indices.exists(index="rag_chunks"):
        return
    es.indices.create(index="rag_chunks", settings={"number_of_replicas": 0}, mappings={"properties": {
        "doc_hash": {"type": "keyword"}, "chunk_idx": {"type": "integer"},
        "content": {"type": "text"}, "parent_content": {"type": "text", "index": False},
        "document_id": {"type": "keyword"}, "version_id": {"type": "keyword"},
        "user_id": {"type": "keyword"}, "page": {"type": "integer"},
        "start_offset": {"type": "integer"},
    }})


def build_rows(chunks: list[dict]) -> list[dict]:
    """把语料行转换成索引行；parent_content 与 content 相同，便于评测端只看 chunk。"""
    rows = []
    for chunk in chunks:
        rows.append({
            "chunk_idx": int(chunk["chunk_index"]),
            "content": chunk["content"],
            "parent_content": chunk["content"],
            "document_id": str(chunk["document_id"]),
            "version_id": "eval-v1",
            "user_id": EVAL_USER,
            "page": 0,
            "start_offset": 0,
            "section": "",
            "title": chunk.get("title", ""),
        })
    return rows


def index_corpus(chunks: list[dict], es, milvus, embedder: LocalOnnxEmbedder, batch_size: int = 64) -> float:
    """按文档分组写入 ES 与 Milvus，返回总耗时秒数。"""
    started = time.perf_counter()
    groups: dict[str, list[dict]] = {}
    for chunk in chunks:
        groups.setdefault(str(chunk["document_id"]), []).append(chunk)
    total = 0
    for document_id, group in groups.items():
        doc_hash = hashlib.sha256(f"eval:{document_id}".encode()).hexdigest()
        rows = build_rows(group)
        for offset in range(0, len(rows), batch_size):
            batch = rows[offset:offset + batch_size]
            vectors = embedder.embed_many([str(row["content"]) for row in batch])
            points = []
            for row, vector in zip(batch, vectors):
                identifier = hashlib.sha256(f"{doc_hash}:{row['chunk_idx']}".encode()).hexdigest()
                payload = dict(row, doc_hash=doc_hash)
                es.index(index="rag_chunks", id=identifier, document=payload, refresh=False)
                points.append(dict(row, doc_hash=doc_hash, id=identifier, vector=vector))
            milvus.upsert(collection_name="rag_chunks", data=points)
            total += len(batch)
            if total % 1000 < batch_size:
                print(f"  已索引 {total}/{len(chunks)} chunks，用时 {time.perf_counter() - started:.0f}s", flush=True)
    es.indices.refresh(index="rag_chunks")
    return time.perf_counter() - started


def lexical_search(es, query: str, top_k: int) -> list[dict]:
    """ES BM25 关键词通道，带用户隔离过滤。"""
    response = es.search(index="rag_chunks", size=top_k * 2, query={
        "bool": {"must": [{"match": {"content": query}}], "filter": [{"term": {"user_id": EVAL_USER}}]},
    })
    return [{"id": hit["_id"], **hit["_source"]} for hit in response["hits"]["hits"]]


def vector_search(milvus, embedder: LocalOnnxEmbedder, query: str, top_k: int) -> list[dict]:
    """Milvus 向量通道，过滤评测用户，避免污染产品数据。"""
    vector = embedder.embed_many([query])[0]
    hits = milvus.search("rag_chunks", [vector], limit=top_k * 2,
                         filter=f'user_id == "{EVAL_USER}"',
                         output_fields=["content", "parent_content", "doc_hash", "chunk_idx",
                                        "document_id", "version_id", "user_id", "page", "start_offset"])[0]
    return [{"id": hit["id"], **hit.get("entity", {})} for hit in hits]


def rrf_fuse(channels: list[list[dict]], top_k: int, k: int = 60) -> list[dict]:
    """与生产一致的倒数排名融合，只在排名层合并。"""
    scores: dict[str, dict] = {}
    for source in channels:
        for rank, item in enumerate(source):
            key = f"{item.get('doc_hash', '')}:{item.get('chunk_idx', item.get('id', ''))}"
            if not key or key == ":":
                continue
            entry = scores.setdefault(key, {**item, "score": 0.0})
            entry["score"] += 1.0 / (k + rank + 1)
    return sorted(scores.values(), key=lambda item: item["score"], reverse=True)[:top_k]


def evaluate(retrieved: list[dict], relevance: dict[str, int], article_id: str = "") -> dict:
    """计算 Recall@K、MRR、nDCG@K，以及是否命中源文章（文章级召回）。"""
    ids = [chunk_identifier(row) for row in retrieved]
    relevant = set(relevance)
    recall = len(relevant & set(ids)) / max(1, len(relevant))
    reciprocal = 0.0
    dcg = 0.0
    for rank, (chunk_id, _) in enumerate(zip(ids, retrieved), start=1):
        gain = relevance.get(chunk_id, 0)
        if gain and reciprocal == 0.0:
            reciprocal = 1.0 / rank
        dcg += (2 ** gain - 1) / math.log2(rank + 1)
    ideal = [value for value in sorted(relevance.values(), reverse=True)]
    idcg = sum((2 ** value - 1) / math.log2(rank + 1) for rank, value in enumerate(ideal, start=1))
    article_hit = bool(article_id) and any(str(row.get("document_id")) == str(article_id) for row in retrieved)
    return {"recall": recall, "mrr": reciprocal, "ndcg": dcg / idcg if idcg else 0.0,
            "article_hit": 1.0 if article_hit else 0.0, "ids": ids}


def main() -> int:
    """跑完整基准并输出对比报告。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="只索引前 N 条用于冒烟")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--reuse-index", action="store_true", help="跳过已有索引检查直接评测")
    args = parser.parse_args()

    chunks = load_jsonl(CORPUS_GZ if CORPUS_GZ.exists() else CORPUS)
    gold = load_jsonl(GOLD)
    if args.limit:
        chunks = chunks[: args.limit]
        allowed = {chunk_identifier(chunk) for chunk in chunks}
        gold = [item for item in gold if allowed & set(item["ground_truth"])]
    print(f"语料 {len(chunks)} chunks，评测集 {len(gold)} queries")

    es = es_client()
    milvus = milvus_client()
    ensure_es_index(es)
    embedder = LocalOnnxEmbedder(str(MODELS))
    print(f"embedding 就绪：{MODELS} dim={embedder.dimension}")

    indexed = milvus.query("rag_chunks", filter=f'user_id == "{EVAL_USER}"',
                           output_fields=["count(*)"])[0]["count(*)"]
    if indexed != len(chunks):
        print(f"当前评测索引 {indexed} 条，开始补齐到 {len(chunks)} 条")
        elapsed = index_corpus(chunks, es, milvus, embedder)
        print(f"索引完成：{len(chunks)} 条，耗时 {elapsed:.1f}s")
    else:
        print(f"复用已有索引：{indexed} 条")

    results = {"lexical": [], "vector": [], "hybrid": []}
    latencies = {"lexical": [], "vector": [], "hybrid": []}
    for item in gold:
        question = item["question"]
        started = time.perf_counter()
        lexical = lexical_search(es, question, args.top_k)
        latencies["lexical"].append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        vector = vector_search(milvus, embedder, question, args.top_k)
        latencies["vector"].append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        hybrid = rrf_fuse([lexical, vector], args.top_k)
        latencies["hybrid"].append((time.perf_counter() - started) * 1000)
        for name, rows in (("lexical", lexical), ("vector", vector), ("hybrid", hybrid)):
            results[name].append({**evaluate(rows[: args.top_k], item["relevance"], item.get("source_article_id", "")),
                                  "query_id": item["query_id"]})

    summary = {}
    for name, rows in results.items():
        summary[name] = {
            f"recall@{args.top_k}": round(statistics.mean(row["recall"] for row in rows), 4),
            "mrr": round(statistics.mean(row["mrr"] for row in rows), 4),
            f"ndcg@{args.top_k}": round(statistics.mean(row["ndcg"] for row in rows), 4),
            f"article_recall@{args.top_k}": round(statistics.mean(row["article_hit"] for row in rows), 4),
            "latency_p50_ms": round(statistics.median(latencies[name]), 1),
            "empty_results": sum(1 for row in rows if not row["ids"]),
        }
    REPORTS.mkdir(exist_ok=True)
    payload = {"corpus_chunks": len(chunks), "queries": len(gold), "top_k": args.top_k,
               "summary": summary, "per_query": results}
    (REPORTS / "rag_benchmark.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"| 通道 | Recall@{args.top_k} | MRR | nDCG@{args.top_k} | 文章级召回@{args.top_k} | P50 延迟(ms) |",
             "| --- | --- | --- | --- | --- | --- |"]
    for name, row in summary.items():
        lines.append(f"| {name} | {row[f'recall@{args.top_k}']:.4f} | {row['mrr']:.4f} | "
                     f"{row[f'ndcg@{args.top_k}']:.4f} | {row[f'article_recall@{args.top_k}']:.4f} | "
                     f"{row['latency_p50_ms']} |")
    (REPORTS / "rag_benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
