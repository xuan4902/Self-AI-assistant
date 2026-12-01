import asyncio

from app.services.agent_service import Agent
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGEngine, serialize_results
from app.services.tool_service import ToolRegistry


def test_rag_result_keeps_stable_document_version_evidence():
    rag = RAGEngine(chunk_size=80, chunk_overlap=10)
    rag.ingest("FastAPI 支持异步 HTTP 接口。", {
        "document_id": "doc-1", "version_id": "v-2", "section": "概述",
    })

    _, results = rag.query("FastAPI 异步")
    first = serialize_results(results)[0]
    assert first["source"]["document_id"] == "doc-1"
    assert first["source"]["version_id"] == "v-2"
    assert first["source"]["section"] == "概述"
    assert first["source"]["chunk_id"].endswith(":0")


def test_rag_query_isolates_user_documents():
    rag = RAGEngine()
    rag.ingest("甲方专属 FastAPI 文档", {"user_id": "alice", "document_id": "a"})
    rag.ingest("乙方专属 FastAPI 文档", {"user_id": "bob", "document_id": "b"})

    _, alice_results = rag.query("FastAPI 文档", user_id="alice")

    assert alice_results
    assert {item.source["document_id"] for item in alice_results} == {"a"}
    assert all(item.source["document_id"] != "b" for item in rag.query("乙方专属", user_id="alice")[1])


def test_rag_agent_local_answer_contains_a_valid_source_id():
    rag = RAGEngine()
    rag.ingest("FastAPI 支持异步接口", {"user_id": "alice", "document_id": "a"})
    agent = Agent(rag, MemoryService(), ToolRegistry())

    response = asyncio.run(agent.process("alice", "FastAPI 异步", use_rag=True))

    source_id = response.search_results[0]["source"]["chunk_id"]
    assert f"[{source_id}]" in response.answer
