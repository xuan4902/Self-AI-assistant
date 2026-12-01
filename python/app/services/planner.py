"""结构化任务计划：生成候选步骤，并在执行前完成预算与依赖校验。"""

from __future__ import annotations

import json
import logging
import re
import secrets

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.tracing import span

logger = logging.getLogger(__name__)

# 计划只允许登记过的动作，避免模型生成任意“伪节点”绕过执行策略。
ALLOWED_ACTIONS = {
    "answer", "rag_search", "generate", "review", "save_document", "tool_call", "summarize",
}


class PlanValidationError(ValueError):
    """计划结构不满足预算、依赖或安全约束。"""


class PlanStep(BaseModel):
    """单个计划步骤，参数在执行时由动作分发器解释。"""
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    action: str
    depends_on: list[str] = Field(default_factory=list)
    params: dict = Field(default_factory=dict)
    side_effect: bool = False
    timeout_ms: int = Field(default=5000, ge=100, le=120000)
    description: str = Field(default="", max_length=200)


class Plan(BaseModel):
    """一次运行的完整计划，包含可解释的生成来源。"""
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=500)
    steps: list[PlanStep]
    planner: str = "rule"
    version: int = 1

    def to_dict(self) -> dict:
        """转换为可持久化和接口返回的字典。"""
        return self.model_dump()


class PlanValidator:
    """校验步骤数量、动作白名单、依赖存在性与无环性。"""

    def __init__(self, max_steps: int = 8, max_total_ms: int = 120000) -> None:
        """设置单次计划允许的步骤和总时长上限。"""
        if max_steps < 1 or max_total_ms < 1:
            raise ValueError("plan budget must be positive")
        self.max_steps = max_steps
        self.max_total_ms = max_total_ms

    def validate(self, plan: Plan) -> Plan:
        """返回校验后的计划；任何一项不满足都抛出可读异常。"""
        if not plan.steps:
            raise PlanValidationError("plan must contain at least one step")
        if len(plan.steps) > self.max_steps:
            raise PlanValidationError(f"plan exceeds max steps: {len(plan.steps)} > {self.max_steps}")
        ids = [step.id for step in plan.steps]
        if len(set(ids)) != len(ids):
            raise PlanValidationError("plan contains duplicate step id")
        for step in plan.steps:
            if step.action not in ALLOWED_ACTIONS:
                raise PlanValidationError(f"unsupported action: {step.action}")
            for dependency in step.depends_on:
                if dependency not in ids:
                    raise PlanValidationError(f"step {step.id} depends on unknown step {dependency}")
                if dependency == step.id:
                    raise PlanValidationError(f"step {step.id} depends on itself")
            if step.side_effect and not str(step.params.get("idempotency_key", "")).strip():
                raise PlanValidationError(f"side-effect step {step.id} requires idempotency_key")
        if sum(step.timeout_ms for step in plan.steps) > self.max_total_ms:
            raise PlanValidationError("plan timeout budget exceeded")
        # Kahn 拓扑排序同时检测环，避免运行期无限等待依赖。
        remaining = {step.id: set(step.depends_on) for step in plan.steps}
        while remaining:
            ready = [step_id for step_id, deps in remaining.items() if not deps]
            if not ready:
                raise PlanValidationError("plan contains a dependency cycle")
            for step_id in ready:
                remaining.pop(step_id)
                for deps in remaining.values():
                    deps.discard(step_id)
        return plan


class Planner:
    """按请求形态生成规则计划，可选调用模型生成结构化计划。"""

    def __init__(
        self,
        llm=None,
        max_steps: int = 8,
        max_total_ms: int = 120000,
        mode: str = "rule",
        has_documents: bool = False,
    ) -> None:
        """保存模型客户端、预算和规划模式。"""
        self.llm = llm
        self.mode = mode if mode in {"rule", "llm", "hybrid"} else "rule"
        self.has_documents = has_documents
        self.validator = PlanValidator(max_steps=max_steps, max_total_ms=max_total_ms)

    async def build(self, query: str, use_rag: bool = False, history: list[dict] | None = None) -> Plan:
        """生成并校验计划；模型计划失败时回退到确定性规则。"""
        plan = self._rule_plan(query, use_rag)
        if self.mode in {"llm", "hybrid"} and self.llm is not None and getattr(self.llm, "available", False):
            with span("planner.llm", mode=self.mode):
                candidate = await self._llm_plan(query, use_rag, history or [])
            if candidate is not None:
                plan = candidate
        return self.validator.validate(plan)

    async def preview(self, query: str, use_rag: bool = False, history: list[dict] | None = None) -> dict:
        """只生成计划、不执行，用于调试和接口预览。"""
        return (await self.build(query, use_rag, history)).to_dict()

    def _rule_plan(self, query: str, use_rag: bool) -> Plan:
        """用确定性规则覆盖常见任务，保证无模型时也能稳定运行。"""
        if use_rag and self._needs_report(query):
            steps = [
                PlanStep(id="research", action="rag_search", params={"query": query}, description="检索授权文档"),
                PlanStep(id="writer", action="generate", depends_on=["research"], description="基于证据生成报告"),
                PlanStep(id="review", action="review", depends_on=["writer"], description="审查事实与结构"),
            ]
            steps.append(PlanStep(id="answer", action="answer", depends_on=["writer", "review"], description="审查后整理最终回答"))
            if self.has_documents and any(word in query for word in ("保存", "文档", "报告")):
                steps.append(PlanStep(
                    id="save_document", action="save_document", depends_on=["answer"], side_effect=True,
                    params={"idempotency_key": self._key("save_document", query), "title": query[:80]},
                    description="保存审查后的报告",
                ))
            return Plan(goal=query, steps=steps, planner="rule")
        if use_rag:
            return Plan(goal=query, steps=[
                PlanStep(id="research", action="rag_search", params={"query": query}, description="检索授权文档"),
                PlanStep(id="answer", action="generate", depends_on=["research"], params={"grounded": True},
                         description="生成带引用回答"),
            ], planner="rule")
        return Plan(goal=query, steps=[PlanStep(id="answer", action="answer", description="直接回答")], planner="rule")

    async def _llm_plan(self, query: str, use_rag: bool, history: list[dict]) -> Plan | None:
        """让模型输出严格 JSON 计划；解析或校验失败时放弃并回退。"""
        prompt = (
            "你是任务规划器。只输出 JSON，格式为 "
            '{"goal":"...","steps":[{"id":"s1","action":"rag_search","depends_on":[],"params":{},"side_effect":false}]}。'
            f"允许的动作：{sorted(ALLOWED_ACTIONS)}；最多 {self.validator.max_steps} 步；"
            "有副作用的步骤必须在 params.idempotency_key 填唯一字符串。"
        )
        context = "\n".join(f"{item.get('role')}: {item.get('content', '')[:200]}" for item in history[-4:])
        try:
            raw = await self.llm.chat(f"历史：{context}\n任务：{query}", prompt, fast=True)
            data = _extract_json(raw)
            plan = Plan.model_validate(data)
            plan.planner = "llm"
            return plan
        except (ValidationError, ValueError, TypeError, KeyError) as error:
            logger.warning("模型计划不可用，回退规则计划：%s", error)
            return None

    @staticmethod
    def _key(action: str, query: str) -> str:
        """为副作用步骤生成稳定且唯一的幂等键。"""
        import hashlib

        digest = hashlib.sha256(f"{action}:{query}".encode("utf-8")).hexdigest()[:16]
        return f"{action}-{digest}-{secrets.token_hex(4)}"

    @staticmethod
    def _needs_report(query: str) -> bool:
        """判断请求是否需要多阶段报告流程。"""
        return any(word in query for word in ("报告", "方案", "总结", "调研", "研究", "分析", "文档"))


def _extract_json(raw: str) -> dict:
    """从模型输出中提取第一个 JSON 对象，容忍代码块包裹。"""
    text = str(raw).strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("model plan is not JSON")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model plan must be an object")
    return data
