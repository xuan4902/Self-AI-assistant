import asyncio

from app.services.rag_service import RAGEngine, serialize_results
from app.services.rag_stages import CitationVerifier, QueryRewriter, Reranker


def test_query_rewriter_resolves_pronoun_with_history_and_keeps_original():
    rewriter = QueryRewriter(max_queries=3)
    queries = rewriter.expand("它的限制是什么？", [{"role": "user", "content": "Milvus 是什么"}])
    assert queries[0] == "它的限制是什么？"
    assert any("Milvus" in query for query in queries[1:])
    assert len(queries) <= 3


def test_rag_returns_page_level_source_when_offsets_are_provided():
    rag = RAGEngine(chunk_size=12, chunk_overlap=2, top_k=2)
    page_one = "第一页介绍 FastAPI 框架。"
    page_two = "第二页补充异步接口约束和部署要求。"
    document = page_one + "\n\n" + page_two
    rag.ingest(document, {
        "document_id": "doc-page", "version_id": "v1",
        "page_offsets": [len(page_one), len(document)],
    })

    _, results = rag.query("异步接口约束")
    first = serialize_results(results)[0]
    assert first["source"]["document_id"] == "doc-page"
    assert first["source"]["page"] == 2


def test_async_query_executes_rewrite_and_rerank_stages():
    rag = RAGEngine(
        chunk_size=40, chunk_overlap=4, top_k=2,
        rewriter=QueryRewriter(max_queries=3), reranker=Reranker(),
    )
    rag.ingest("Milvus 是向量数据库，支持近似最近邻检索。", {"document_id": "m", "user_id": "u1"})
    rag.ingest("FastAPI 是 Python Web 框架，支持异步接口。", {"document_id": "f", "user_id": "u1"})
    trace = {}

    _, results = asyncio.run(rag.aquery(
        "它的限制是什么？", user_id="u1",
        history=[{"role": "user", "content": "Milvus 是什么"}],
        rewrite=True, rerank=True, trace_out=trace,
    ))

    assert trace["queries"][0] == "它的限制是什么？"
    assert trace["candidate_count"] >= 1
    assert trace["rerank_stage"] in {"local", "llm", "local-fallback"}
    assert results and results[0].source["page"] == 1


def test_citation_verifier_rejects_unknown_or_missing_sources():
    verifier = CitationVerifier()
    allowed = {"doc-a:0", "doc-b:1"}

    assert verifier.ensure("结论 A [doc-a:0]，结论 B [doc-b:1]。", allowed).startswith("结论 A")
    assert verifier.ensure("结论 [doc-x:9]", allowed).startswith("依据不足")
    assert verifier.ensure("没有来源的结论", allowed).startswith("依据不足")
