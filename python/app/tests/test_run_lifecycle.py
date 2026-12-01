import asyncio

from app.crud.runs import MemoryRunRepository, SQLiteRunRepository
from app.services.agent_service import Agent
from app.services.document_service import DocumentLibrary
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGEngine
from app.services.tool_service import ToolRegistry


def test_report_run_persists_plan_steps_events_and_document():
    async def scenario(tmp_path):
        rag = RAGEngine(chunk_size=40, chunk_overlap=4, top_k=2)
        rag.ingest("FastAPI 是 Python Web 框架，支持异步接口。", {"user_id": "alice", "document_id": "d1"})
        documents = DocumentLibrary(tmp_path / "docs", rag=rag)
        runs = MemoryRunRepository()
        agent = Agent(rag, MemoryService(), ToolRegistry(), documents=documents, runs=runs,
                      graph_settings={"max_retries": 0, "max_plan_steps": 8})

        response = await agent.process("alice", "生成一份 FastAPI 调研报告并保存", use_rag=True)

        assert response.mode == "rag_agent"
        assert response.plan and len(response.plan["steps"]) >= 4
        assert response.search_results
        run = runs.get(response.run_id, "alice")
        assert run["status"] == "completed" and run["has_plan"] is True
        node_ids = {step["node_id"] for step in runs.get_steps(response.run_id, "alice")}
        assert {"research", "writer", "review", "save_document"} <= node_ids
        assert any(event["event_type"] == "plan.created" for event in runs.get_events(response.run_id, "alice"))
        assert len(documents.list()) == 1

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(scenario(Path(directory)))


class FlakyLLM:
    available = True

    def __init__(self):
        self.calls = 0

    async def chat(self, message, prompt="", fast=False):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("model timeout")
        return "恢复后的报告正文"


def test_failed_run_can_resume_without_repeating_completed_read_node():
    async def scenario(tmp_path):
        rag = RAGEngine(chunk_size=40, chunk_overlap=4, top_k=2)
        rag.ingest("Milvus 是向量数据库。", {"user_id": "alice", "document_id": "d1"})
        documents = DocumentLibrary(tmp_path / "docs", rag=rag)
        runs = MemoryRunRepository()
        llm = FlakyLLM()
        settings = {"max_retries": 0, "max_plan_steps": 8}
        agent = Agent(rag, MemoryService(), ToolRegistry(), llm=llm, documents=documents, runs=runs,
                      graph_settings=settings)

        response = await agent.process("alice", "生成一份 Milvus 调研报告并保存", use_rag=True)
        assert response.status == "failed"
        assert runs.get(response.run_id, "alice")["status"] == "failed"

        resumed = await agent.resume_run("alice", response.run_id)

        assert resumed.answer == "恢复后的报告正文"
        assert runs.get(response.run_id, "alice")["status"] == "completed"
        research_done = [step for step in runs.get_steps(response.run_id, "alice")
                         if step["node_id"] == "research" and step["status"] == "done"]
        assert len(research_done) == 1
        assert len(documents.list()) == 1

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(scenario(Path(directory)))


def test_sqlite_run_repository_survives_process_restart(tmp_path):
    path = tmp_path / "runs.sqlite3"
    first = SQLiteRunRepository(path)
    first.create("run-1", "alice", request_id="req-1")
    first.save_plan("run-1", "alice", {"goal": "g", "steps": [{"id": "s1", "action": "answer"}]})
    first.record_step("run-1", "alice", "s1", "done", output={"answer": "ok"})
    first.record_event("run-1", "plan.created", {"steps": 1}, user_id="alice")
    first.finish("run-1", "alice", "completed")

    second = SQLiteRunRepository(path)

    assert second.get("run-1", "alice")["status"] == "completed"
    assert second.get_plan("run-1", "alice")["goal"] == "g"
    assert second.get_steps("run-1", "alice")[0]["output"] == {"answer": "ok"}
    assert second.get_events("run-1", "alice")[0]["event_type"] == "plan.created"
    assert second.get("run-1", "bob") is None
