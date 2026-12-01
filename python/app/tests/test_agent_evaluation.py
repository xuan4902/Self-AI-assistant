from app.evaluation.agent import run_cases


def test_agent_evaluation_reports_plan_and_execution(tmp_path):
    """评估脚本应产出计划有效性与执行成功率，而不是只跑通流程。"""
    cases = [
        {"id": "direct", "query": "你好", "expect_actions": ["answer"]},
        {"id": "rag", "query": "FastAPI 异步接口是什么", "use_rag": True,
         "expect_actions": ["rag_search", "generate"]},
    ]

    report = run_cases(cases, tmp_path)

    assert report["case_count"] == 2
    assert report["task_success_rate"] == 1.0
    assert report["plan_valid_rate"] == 1.0
    assert report["plan_action_match_rate"] == 1.0
    assert all(item["status"] == "completed" for item in report["cases"])
