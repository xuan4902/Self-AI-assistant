import asyncio

import pytest

from app.services.planner import Plan, Planner, PlanStep, PlanValidationError, PlanValidator


def test_report_plan_contains_dependent_steps_and_save_key():
    planner = Planner(has_documents=True)
    plan = asyncio.run(planner.build("生成一份 FastAPI 调研报告并保存", use_rag=True))

    assert plan.planner == "rule"
    actions = [step.action for step in plan.steps]
    assert "rag_search" in actions and "generate" in actions and "review" in actions
    save = next(step for step in plan.steps if step.action == "save_document")
    assert save.side_effect is True and save.params["idempotency_key"]
    writer = next(step for step in plan.steps if step.id == "writer")
    assert writer.depends_on == ["research"]
    review = next(step for step in plan.steps if step.id == "review")
    answer = next(step for step in plan.steps if step.id == "answer")
    assert review.depends_on == ["writer"]
    assert answer.depends_on == ["writer", "review"]
    assert save.depends_on == ["answer"]


def test_validator_rejects_cycle_and_side_effect_without_key():
    validator = PlanValidator(max_steps=4)
    with pytest.raises(PlanValidationError, match="cycle"):
        validator.validate(Plan(goal="环", steps=[
            PlanStep(id="a", action="answer", depends_on=["b"]),
            PlanStep(id="b", action="answer", depends_on=["a"]),
        ]))
    with pytest.raises(PlanValidationError, match="idempotency_key"):
        validator.validate(Plan(goal="写", steps=[
            PlanStep(id="write", action="save_document", side_effect=True),
        ]))


def test_validator_rejects_step_budget_and_unknown_action():
    validator = PlanValidator(max_steps=2)
    with pytest.raises(PlanValidationError, match="max steps"):
        validator.validate(Plan(goal="多", steps=[
            PlanStep(id="a", action="answer"), PlanStep(id="b", action="answer"), PlanStep(id="c", action="answer"),
        ]))
    with pytest.raises(PlanValidationError, match="unsupported"):
        validator.validate(Plan(goal="坏", steps=[PlanStep(id="a", action="shell")]))


def test_llm_planner_falls_back_when_output_is_not_json():
    class BadLLM:
        available = True

        async def chat(self, message, prompt="", fast=False):
            return "这不是 JSON"

    planner = Planner(llm=BadLLM(), mode="llm")
    plan = asyncio.run(planner.build("FastAPI 是什么", use_rag=True))

    assert plan.planner == "rule"
    assert [step.id for step in plan.steps] == ["research", "answer"]
