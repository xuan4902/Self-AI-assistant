"""一次性实验：在已建好的 10k 评测索引上比较 RRF 通道权重与候选深度。

不写入生产代码，只输出选型依据；指标口径与 real_rag_benchmark 一致。
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from app.services.embedding import LocalOnnxEmbedder  # noqa: E402
from evaluation.real_rag_benchmark import (  # noqa: E402
    GOLD,
    MODELS,
    es_client,
    evaluate,
    lexical_search,
    load_jsonl,
    milvus_client,
    vector_search,
)

WEIGHTS = [(1.0, 0.0), (1.0, 0.3), (1.0, 0.5), (1.0, 0.7), (0.7, 1.0), (0.5, 1.0), (1.0, 1.0)]
DEPTH = 20


def weighted_fuse(channels, top_k, weights, k=60):
    """按通道权重累加 RRF 分数。"""
    scores = {}
    for weight, source in zip(weights, channels):
        for rank, item in enumerate(source):
            key = f"{item.get('doc_hash', '')}:{item.get('chunk_idx', item.get('id', ''))}"
            if not key or key == ":":
                continue
            entry = scores.setdefault(key, {**item, "score": 0.0})
            entry["score"] += weight / (k + rank + 1)
    return sorted(scores.values(), key=lambda item: item["score"], reverse=True)[:top_k]


def main() -> int:
    """跑权重网格并打印各指标。"""
    gold = load_jsonl(GOLD)
    es = es_client()
    milvus = milvus_client()
    embedder = LocalOnnxEmbedder(str(MODELS))
    rows = {weight: {"recall": [], "mrr": [], "ndcg": []} for weight in WEIGHTS}
    for item in gold:
        lexical = lexical_search(es, item["question"], DEPTH)
        vector = vector_search(milvus, embedder, item["question"], DEPTH)
        for weight in WEIGHTS:
            fused = weighted_fuse([lexical, vector], 5, weight)
            metric = evaluate(fused, item["relevance"])
            for key in ("recall", "mrr", "ndcg"):
                rows[weight][key].append(metric[key])
    result = {}
    for weight, values in rows.items():
        result[f"{weight[0]}:{weight[1]}"] = {
            key: round(statistics.mean(value), 4) for key, value in values.items()
        }
    print(json.dumps(result, indent=2))
    (ROOT / "reports" / "rag_weight_tuning.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
