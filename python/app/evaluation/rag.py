"""在固定数据集上测量 RAG 召回、排序、引用支撑与无答案拒答。"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import math
from pathlib import Path
from time import perf_counter

from app.services.rag_service import RAGEngine, serialize_results
from app.services.rag_stages import QueryRewriter, Reranker


def evaluate_cases(cases: list[dict], top_k: int = 3, rewrite: bool = False,
                   rerank: bool = False) -> dict:
    """逐题建立隔离索引，计算检索与引用指标。"""
    details = []
    for case in cases:
        engine = RAGEngine(
            top_k=top_k,
            rewriter=QueryRewriter(max_queries=3) if rewrite else None,
            reranker=Reranker() if rerank else None,
        )
        for document in case["documents"]:
            engine.ingest(document["text"], {
                "document_id": document["id"], "version_id": document.get("version_id", "v1"),
                "page_offsets": document.get("page_offsets", []),
            })
        started = perf_counter()
        _, results = asyncio.run(engine.aquery(
            case["question"], rewrite=rewrite, rerank=rerank,
        ))
        latency_ms = round((perf_counter() - started) * 1000, 3)
        rows = serialize_results(results)
        retrieved = list(dict.fromkeys(item["source"].get("document_id", "") for item in rows))
        expected = case.get("expected_document_id")
        rank = retrieved.index(expected) + 1 if expected in retrieved else None
        expected_terms = [str(term).lower() for term in case.get("expected_terms", [])]
        retrieved_text = "\n".join(
            str(item.get("chunk", {}).get("content", "")) for item in rows[:top_k]
        ).lower()
        evidence_coverage = (
            all(term in retrieved_text for term in expected_terms) if expected_terms else None
        )
        citation_support = _citation_support(case, rows, expected_terms)
        details.append({
            "id": case["id"], "expected_document_id": expected,
            "retrieved_document_ids": retrieved, "rank": rank,
            "support_terms": expected_terms, "evidence_coverage": evidence_coverage,
            "citation_supported": citation_support,
            "refused": not rows, "latency_ms": latency_ms,
        })
    answerable = [item for item in details if item["expected_document_id"] is not None]
    unanswerable = [item for item in details if item["expected_document_id"] is None]
    latencies = sorted(item["latency_ms"] for item in details)
    return {
        "case_count": len(details), "top_k": top_k,
        "recall_at_k": _mean([item["rank"] is not None for item in answerable]),
        # MRR 的分母必须是全部可答案样本，未召回按 0 计，不能只对 rank 非空求平均。
        "mrr": _mean([1 / item["rank"] if item["rank"] is not None else 0.0 for item in answerable]),
        "ndcg_at_k": _mean([_ndcg(item["rank"], top_k) for item in answerable]),
        "evidence_coverage_rate": _mean([
            bool(item["evidence_coverage"]) for item in details
            if item["evidence_coverage"] is not None
        ]),
        # 只有数据集带 answer/citations 时才计算引用支撑率；检索结果不能冒充引用忠实度。
        "citation_support_rate": _mean([
            bool(item["citation_supported"]) for item in details
            if item["citation_supported"] is not None
        ]),
        "citation_support_evaluated": sum(1 for item in details if item["citation_supported"] is not None),
        "no_answer_refusal_rate": _mean([item["refused"] for item in unanswerable]),
        "refusal_accuracy": _mean([
            item["refused"] if item["expected_document_id"] is None else not item["refused"]
            for item in details
        ]),
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
        "cases": details,
    }


def _citation_support(case: dict, rows: list[dict], expected_terms: list[str]) -> bool | None:
    """检查答案引用的来源是否真的支撑结论；没有答案标注时返回 None。"""
    citations = case.get("citations")
    if citations is None:
        return None
    cited_ids = {str(value.get("document_id", "")) for value in citations if isinstance(value, dict)}
    cited_text = "\n".join(
        str(item.get("chunk", {}).get("content", "")).lower()
        for item in rows
        if str(item.get("source", {}).get("document_id", "")) in cited_ids
    )
    return bool(citations) and all(term in cited_text for term in expected_terms)


def _mean(values: list) -> float | None:
    """返回布尔或数值列表的均值；空列表返回 None。"""
    return round(sum(1.0 if value is True else value for value in values) / len(values), 4) if values else None


def _ndcg(rank: int | None, top_k: int) -> float:
    """二值相关性下的 nDCG@K。"""
    if rank is None or rank > top_k:
        return 0.0
    return round(1 / math.log2(rank + 1), 4)


def _percentile(values: list[float], percentile: int) -> float | None:
    """用最近秩法计算分位数，样本很小时也能稳定输出。"""
    if not values:
        return None
    index = max(0, math.ceil(len(values) * percentile / 100) - 1)
    return values[index]


def _write_csv(path: Path, details: list[dict]) -> None:
    """把逐题结果写成可复现的 CSV。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "id", "expected_document_id", "retrieved_document_ids", "rank",
            "evidence_coverage", "citation_supported", "refused", "latency_ms",
        ])
        writer.writeheader()
        for item in details:
            row = dict(item)
            row["retrieved_document_ids"] = "|".join(row["retrieved_document_ids"])
            writer.writerow({key: row[key] for key in writer.fieldnames})


def main() -> None:
    """从 JSON 数据集生成可保存、可比较的评估报告。"""
    parser = argparse.ArgumentParser(description="评估本地 RAG 检索与引用")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--rewrite", action="store_true", help="开启规则查询改写")
    parser.add_argument("--rerank", action="store_true", help="开启本地候选精排")
    args = parser.parse_args()
    raw = args.dataset.read_bytes()
    cases = json.loads(raw.decode("utf-8"))
    report = evaluate_cases(cases, args.top_k, args.rewrite, args.rerank)
    report["dataset_sha256"] = hashlib.sha256(raw).hexdigest()
    report["mode"] = "local-retrieval"
    report["stages"] = {"rewrite": "rule" if args.rewrite else "off",
                        "rerank": "local" if args.rerank else "off"}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_csv(args.out.with_suffix(".csv"), report["cases"])
    print(f"已评估 {report['case_count']} 条样例，报告：{args.out}")


if __name__ == "__main__":
    main()
