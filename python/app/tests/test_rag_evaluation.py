from app.evaluation.rag import evaluate_cases


def test_rag_evaluation_reports_recall_refusal_and_case_details():
    cases = [
        {"id": "hit", "documents": [{"id": "d1", "text": "FastAPI 支持异步 HTTP 服务"}],
         "question": "FastAPI 异步", "expected_document_id": "d1"},
        {"id": "missing", "documents": [{"id": "d2", "text": "Milvus 负责向量检索"}],
         "question": "天气怎么样", "expected_document_id": None},
    ]

    report = evaluate_cases(cases)

    assert report["case_count"] == 2
    assert report["recall_at_k"] == 1.0
    assert report["no_answer_refusal_rate"] == 1.0
    assert report["cases"][0]["retrieved_document_ids"] == ["d1"]
