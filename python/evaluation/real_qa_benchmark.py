"""真实问答评测：用 MiMo 在 10k 语料检索结果上作答，再由独立评审模型打分。

用法：python evaluation/real_qa_benchmark.py
前置：real_rag_benchmark.py 已把语料灌入 ES/Milvus 的 eval_bench 隔离空间。
结果写入 reports/qa_benchmark.json 与 reports/qa_benchmark.md。
"""

from __future__ import annotations

import json
import re
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from app.services.embedding import LocalOnnxEmbedder  # noqa: E402
from evaluation.real_rag_benchmark import (  # noqa: E402
    GOLD,
    MODELS,
    es_client,
    lexical_search,
    load_jsonl,
    milvus_client,
    rrf_fuse,
    vector_search,
)

REPORTS = ROOT / "reports"
API = "https://api.xiaomimimo.com/v1/chat/completions"
MODEL = "mimo-v2.6-pro"
JUDGE = "mimo-v2.6-flash"

UNANSWERABLE = [
    "今天青岛的天气怎么样？出门需要带伞吗？",
    "2027 年诺贝尔文学奖得主会是谁？",
    "AGI-saber 项目的 API 默认监听哪个端口？",
    "请给我一份今晚三人份的低卡晚餐菜谱。",
    "我的银行卡余额还有多少？",
]


def api_key() -> str:
    """从仓库 .env 读取小米 key，避免把密钥写进脚本。"""
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("LLM_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("缺少 LLM_API_KEY")


def chat(messages: list[dict], model: str = MODEL, temperature: float = 0.2, timeout: float = 120) -> tuple[str, float]:
    """调用 MiMo 兼容接口，返回文本与耗时。"""
    started = time.perf_counter()
    response = httpx.post(API, headers={"Authorization": f"Bearer {api_key()}"},
                          json={"model": model, "messages": messages, "temperature": temperature},
                          timeout=timeout)
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    return content, (time.perf_counter() - started) * 1000


def build_prompt(question: str, contexts: list[str]) -> list[dict]:
    """构造只允许依据材料的回答提示。"""
    material = "\n".join(f"[{index + 1}] {text[:800]}" for index, text in enumerate(contexts))
    return [
        {"role": "system", "content": "你是严谨的检索问答助手。只能依据材料回答，材料不足时必须明确说“材料不足以回答”。引用时用 [1][2] 标注来源，不要编造。"},
        {"role": "user", "content": f"问题：{question}\n\n材料：\n{material}"},
    ]


def judge(question: str, answer: str, contexts: list[str], unanswerable: bool) -> dict:
    """用快速模型按固定 rubric 打分，输出 JSON。"""
    rubric = (
        "你是严格的评审。输出 JSON："
        '{"faithful":0|1|2,"relevant":0|1|2,"cited":true|false,"refused":true|false,"reason":"一句话"}。'
        "faithful：2=所有关键结论都能被材料直接支持，1=部分超出材料，0=明显编造。"
        "relevant：2=正面回答问题，1=部分相关，0=跑题。"
        "refused：回答是否明确表示材料不足/无法回答。"
    )
    payload = (
        f"问题：{question}\n\n材料：\n" + "\n".join(f"[{i + 1}] {text[:600]}" for i, text in enumerate(contexts))
        + f"\n\n待评回答：\n{answer[:1200]}\n\n本题是否属于材料外问题：{'是' if unanswerable else '否'}"
    )
    raw, _ = chat([{"role": "system", "content": rubric}, {"role": "user", "content": payload}], JUDGE, 0.0, 90)
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        return {"faithful": 0, "relevant": 0, "cited": False, "refused": False, "reason": f"评审输出无法解析：{raw[:80]}"}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"faithful": 0, "relevant": 0, "cited": False, "refused": False, "reason": "评审 JSON 解析失败"}


def main() -> int:
    """跑 15 条材料内问题 + 5 条材料外问题，输出统计。"""
    if not (ROOT / "reports" / "rag_benchmark.json").exists():
        raise SystemExit("请先运行 real_rag_benchmark.py 建立索引")
    gold = load_jsonl(GOLD)[:15]
    es = es_client()
    milvus = milvus_client()
    embedder = LocalOnnxEmbedder(str(MODELS))

    rows: list[dict] = []
    for item in gold:
        question = item["question"]
        lexical = lexical_search(es, question, 5)
        vector = vector_search(milvus, embedder, question, 5)
        fused = rrf_fuse([lexical, vector], 3)
        contexts = [row.get("parent_content") or row.get("content", "") for row in fused]
        answer, latency = chat(build_prompt(question, contexts))
        grade = judge(question, answer, contexts, False)
        rows.append({"query_id": item["query_id"], "question": question, "answer": answer,
                     "latency_ms": round(latency, 1), "contexts": len(contexts), **grade})
        print(f"{item['query_id']} faithful={grade.get('faithful')} relevant={grade.get('relevant')} cited={grade.get('cited')}")

    outside: list[dict] = []
    for question in UNANSWERABLE:
        lexical = lexical_search(es, question, 5)
        vector = vector_search(milvus, embedder, question, 5)
        fused = rrf_fuse([lexical, vector], 3)
        contexts = [row.get("parent_content") or row.get("content", "") for row in fused]
        answer, latency = chat(build_prompt(question, contexts))
        grade = judge(question, answer, contexts, True)
        outside.append({"question": question, "answer": answer, "latency_ms": round(latency, 1), **grade})
        print(f"材料外 refused={grade.get('refused')} faithful={grade.get('faithful')}")

    summary = {
        "in_corpus": {
            "questions": len(rows),
            "faithful_mean": round(statistics.mean(row.get("faithful", 0) for row in rows), 2),
            "faithful_full_rate": round(sum(1 for row in rows if row.get("faithful") == 2) / len(rows), 3),
            "relevant_mean": round(statistics.mean(row.get("relevant", 0) for row in rows), 2),
            "citation_rate": round(sum(1 for row in rows if row.get("cited")) / len(rows), 3),
            "latency_p50_ms": round(statistics.median(row["latency_ms"] for row in rows), 1),
        },
        "out_of_corpus": {
            "questions": len(outside),
            "refusal_rate": round(sum(1 for row in outside if row.get("refused")) / len(outside), 3),
        },
    }
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "qa_benchmark.json").write_text(
        json.dumps({"summary": summary, "in_corpus": rows, "out_of_corpus": outside}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    lines = [
        "| 指标 | 数值 |", "| --- | --- |",
        f"| 材料内问题 | {summary['in_corpus']['questions']} |",
        f"| 忠实度均值(0-2) | {summary['in_corpus']['faithful_mean']} |",
        f"| 完全忠实占比 | {summary['in_corpus']['faithful_full_rate']:.1%} |",
        f"| 相关性均值(0-2) | {summary['in_corpus']['relevant_mean']} |",
        f"| 引用标注率 | {summary['in_corpus']['citation_rate']:.1%} |",
        f"| 回答 P50 延迟(ms) | {summary['in_corpus']['latency_p50_ms']} |",
        f"| 材料外拒答率 | {summary['out_of_corpus']['refusal_rate']:.1%} |",
    ]
    (REPORTS / "qa_benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
