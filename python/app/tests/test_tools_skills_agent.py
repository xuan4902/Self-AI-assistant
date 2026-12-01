import asyncio

from app.core.container import build_services
from app.core.settings import AuthSettings, Settings
from app.services.agent_service import Agent, AgentResponse
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGEngine
from app.services.skill_service import SkillService
from app.services.tool_service import Tool, ToolRegistry


def test_tool_registry_executes_registered_tool():
    registry = ToolRegistry()
    registry.register(Tool("echo", "回显", [{"name": "text", "type": "string", "required": True}], lambda p: p["text"]))
    result = asyncio.run(registry.call("echo", {"text": "hello"}))
    assert result == {"tool_name": "echo", "params": {"text": "hello"}, "tool_result": "hello"}


def test_skill_install_toggle_and_tool_exposure():
    skills = SkillService()
    featured = skills.marketplace()["featured"]
    skill_id = featured[0]["id"]
    skills.install("1", skill_id)
    skills.toggle("1", skill_id, True)

    assert skills.installed("1")[0]["enabled"] is True
    assert any(name.startswith("skill_") for name in skills.enabled_tools("1"))
    assert skills.uninstall("1", skill_id) is True


def test_agent_routes_rag_and_streams_contract_events():
    rag = RAGEngine(chunk_size=40, chunk_overlap=4, top_k=2)
    rag.ingest("FastAPI 是 Python 的 Web 框架。", {"user_id": "1"})
    agent = Agent(rag=rag, memory=MemoryService(), tools=ToolRegistry())

    response = asyncio.run(agent.process("1", "FastAPI 是什么", use_rag=True))
    assert isinstance(response, AgentResponse)
    assert response.mode == "rag"
    assert response.search_results

    events = asyncio.run(_collect(agent, "1", "你好", False))
    names = [name for name, _ in events]
    assert names[0] == "route"
    assert "token" in names
    assert names[-1] == "done"


def test_agent_falls_back_when_tool_is_unavailable():
    async def broken(_):
        raise RuntimeError("offline")

    tools = ToolRegistry()
    tools.register(Tool("search_web", "搜索", [{"name": "query", "required": True}], broken))
    agent = Agent(RAGEngine(), MemoryService(), tools)
    response = asyncio.run(agent.process("1", "搜索最新消息"))
    assert response.mode == "react"
    assert "Mock 回答" in response.answer
    assert response.tool_call is None


def test_local_sandbox_is_not_exposed_as_chat_command_tool(tmp_path):
    settings = Settings(
        auth=AuthSettings(jwt_secret="s" * 32),
        sandbox={"enabled": True, "backend": "local"},
    )

    services = build_services(settings, tmp_path)

    assert "exec_command" not in services.tools.all()


async def _collect(agent, user_id, message, use_rag):
    return [(event, data) async for event, data in agent.stream(user_id, message, use_rag)]
