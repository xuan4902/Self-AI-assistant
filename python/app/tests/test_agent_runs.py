import asyncio

from app.crud.runs import MemoryRunRepository
from app.services.agent_service import Agent
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGEngine
from app.services.tool_service import ToolRegistry


class SlowLLM:
    available = True

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def chat(self, message, prompt=""):
        self.started.set()
        await self.release.wait()
        return "完成"


class StreamingLLM:
    """只实现 stream 的最小模型替身，验证 token 在完成前就到达调用方。"""

    available = True

    def __init__(self):
        self.release = asyncio.Event()
        self.closed = False

    async def stream(self, message, prompt=""):
        try:
            yield "第一段"
            await self.release.wait()
            yield "第二段"
        finally:
            self.closed = True

    async def chat(self, message, prompt=""):
        return "完整答案"


def test_cancel_one_user_run_does_not_interrupt_another_run():
    async def scenario():
        llm = SlowLLM()
        runs = MemoryRunRepository()
        agent = Agent(RAGEngine(), MemoryService(), ToolRegistry(), llm=llm, runs=runs)
        first_id = agent.open_run("u1")
        second_id = agent.open_run("u2")
        first = asyncio.create_task(agent.process("u1", "第一个请求", run_id=first_id))
        second = asyncio.create_task(agent.process("u2", "第二个请求", run_id=second_id))
        await llm.started.wait()

        assert agent.cancel("u2", first_id) is False
        assert agent.cancel("u1", first_id) is True
        llm.release.set()
        first_result, second_result = await asyncio.gather(first, second)
        assert first_result.interrupted is True
        assert second_result.interrupted is False
        assert second_result.answer == "完成"
        assert first_result.run_id == first_id
        assert second_result.run_id == second_id
        assert runs.get(first_id, "u1")["status"] == "cancelled"
        assert runs.get(second_id, "u2")["status"] == "completed"

    asyncio.run(scenario())


def test_cancelled_stream_does_not_commit_assistant_answer():
    async def scenario():
        runs = MemoryRunRepository()
        memory = MemoryService()
        agent = Agent(RAGEngine(), memory, ToolRegistry(), runs=runs)
        run_id = agent.open_run("alice")
        events = agent.stream("alice", "请详细解释一下 FastAPI 的异步处理机制", run_id=run_id)
        while True:
            name, _ = await anext(events)
            if name == "token":
                break
        assert agent.cancel("alice", run_id)
        remaining = [event async for event in events]

        assert remaining[-1][1]["interrupted"] is True
        assert all(message["role"] != "assistant" for message in memory.state("alice")["short_term"])
        assert runs.get(run_id, "alice")["status"] == "cancelled"

    asyncio.run(scenario())


def test_streaming_token_ttft_and_cancel_closes_stream():
    async def scenario():
        llm = StreamingLLM()
        runs = MemoryRunRepository()
        memory = MemoryService()
        agent = Agent(RAGEngine(), memory, ToolRegistry(), llm=llm, runs=runs)
        run_id = agent.open_run("alice")
        events = agent.stream("alice", "你好", run_id=run_id)
        while True:
            name, data = await anext(events)
            if name == "token":
                assert data["content"] == "第一段"
                break
        assert agent.cancel("alice", run_id)
        remaining = [event async for event in events]
        assert remaining[-1][1]["interrupted"] is True
        assert llm.closed is True
        assert all(message["role"] != "assistant" for message in memory.state("alice")["short_term"])
        assert runs.get(run_id, "alice")["status"] == "cancelled"

    asyncio.run(scenario())


def test_aborting_unstarted_stream_closes_run():
    runs = MemoryRunRepository()
    agent = Agent(RAGEngine(), MemoryService(), ToolRegistry(), runs=runs)
    run_id = agent.open_run("alice")

    agent.abort_run("alice", run_id)

    assert runs.get(run_id, "alice")["status"] == "cancelled"
    assert run_id not in agent._runs
