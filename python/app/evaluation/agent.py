"""Agent 离线评估：计划有效率、任务成功率、步骤数和副作用幂等覆盖。"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from pathlib import Path

from app.services.agent_service import Agent
from app.services.document_service import DocumentLibrary
from app.services.memory_service import MemoryService
from app.services.planner import Plan, PlanValidator
from app.services.rag_service import RAGEngine
from app.services.tool_service import Tool, ToolRegistry


def build_agent(data_dir: Path) -> Agent:
    """构造完全本地、可重复的 Agent，避免评估依赖外部模型和网络。"""
    rag = RAGEngine(chunk_size=60, chunk_overlap=8, top_k=2)
    for document_id, text in (
        ("doc-fastapi", "FastAPI 支持异步 HTTP 接口和依赖注入。"),
        ("doc-milvus", "Milvus 存储向量并执行相似度检索。"),
        ("doc-memory", "长期记忆需要按用户隔离并定期淘汰。"),
    ):
        rag.ingest(text, {"document_id": document_id, "user_id": "eval"})

    async def search(params):
        return "搜索结果：AGI 行业本周发布新模型"

    tools = ToolRegistry()
    tools.register(Tool("search_web", "搜索互联网", [{"name": "query", "type": "string", "required": True}],
                        search, retryable=True))
    documents = DocumentLibrary(data_dir / "documents", rag=rag)
    return Agent(rag, MemoryService(), tools, documents=documents, runs=None,
                 graph_settings={"max_retries": 0, "max_plan_steps": 8})


def run_cases(cases: list[dict], data_dir: Path) -> dict:
    """逐条执行案例并计算统一指标。"""
    validator = PlanValidator(max_steps=8)
    details = []
    for case in cases:
        agent = build_agent(data_dir / case["id"])
        try:
            response = asyncio.run(agent.process("eval", case["query"], case.get("use_rag", False)))
            plan = response.plan or {}
            plan_valid = False
            if plan:
                plan_valid = bool(validator.validate(Plan.model_validate(plan)))
            actions = [step.get("action") for step in plan.get("steps", [])]
            side_effects = [step for step in plan.get("steps", []) if step.get("side_effect")]
            idempotent = all(step.get("params", {}).get("idempotency_key") for step in side_effects)
            details.append({
                "id": case["id"], "status": response.status, "mode": response.mode,
                "steps": len(response.steps), "actions": actions, "plan_valid": plan_valid,
                "expected_actions_ok": all(action in actions for action in case.get("expect_actions", [])),
                "side_effect_idempotent": idempotent if side_effects else True,
                "answer_chars": len(response.answer), "run_id": response.run_id,
            })
        except Exception as error:
            details.append({"id": case["id"], "status": "exception", "error": str(error)})
    completed = [item for item in details if item.get("status") == "completed"]
    action_cases = [item for item in details if "expected_actions_ok" in item]
    side_cases = [item for item in details if "side_effect_idempotent" in item]
    return {
        "case_count": len(details),
        "task_success_rate": round(len(completed) / len(details), 4) if details else None,
        "plan_valid_rate": round(sum(item["plan_valid"] for item in action_cases) / len(action_cases), 4) if action_cases else None,
        "plan_action_match_rate": round(sum(item["expected_actions_ok"] for item in action_cases) / len(action_cases), 4) if action_cases else None,
        "side_effect_idempotency_rate": round(sum(item["side_effect_idempotent"] for item in side_cases) / len(side_cases), 4) if side_cases else None,
        "avg_steps": round(sum(item.get("steps", 0) for item in completed) / len(completed), 2) if completed else None,
        "cases": details,
    }


def main() -> None:
    """从 JSON 数据集生成 Agent 评估报告和 CSV。"""
    parser = argparse.ArgumentParser(description="评估 Agent 计划与执行")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, default=Path(".data/eval-agent"))
    args = parser.parse_args()
    cases = json.loads(args.dataset.read_text(encoding="utf-8"))
    report = run_cases(cases, args.data_dir)
    report["mode"] = "local-deterministic"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with args.out.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=["id", "status", "mode", "steps", "answer_chars"])
        writer.writeheader()
        for item in report["cases"]:
            writer.writerow({key: item.get(key, "") for key in writer.fieldnames})
    print(f"已评估 {report['case_count']} 条 Agent 样例，报告：{args.out}")


if __name__ == "__main__":
    main()
