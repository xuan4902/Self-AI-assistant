"""Unified chat, RAG, tool and sub-agent orchestration."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator
from uuid import uuid4

from app.services.document_service import DocumentLibrary
from app.services.llm_service import LLMClient
from app.services.graph_runtime import GraphNode, GraphRuntime
from app.services.memory_service import MemoryService
from app.services.rag_service import RAGEngine, serialize_results
from app.services.skill_service import SkillService
from app.services.tool_service import ToolRegistry


@dataclass
class AgentResponse:
    query: str
    answer: str
    mode: str
    steps: list[dict] = field(default_factory=list)
    tool_call: dict | None = None
    search_results: list[dict] = field(default_factory=list)
    task: dict | None = None
    extracted_info: str = ""
    short_term_count: int = 0
    long_term_count: int = 0
    preferences: dict[str, str] = field(default_factory=dict)
    interrupted: bool = False

    def to_dict(self) -> dict:
        value = asdict(self)
        return {key: item for key, item in value.items() if item not in (None, [], "") or key in {"steps", "search_results", "extracted_info"}}


class Agent:
    def __init__(
        self,
        rag: RAGEngine,
        memory: MemoryService,
        tools: ToolRegistry,
        llm: LLMClient | None = None,
        skills: SkillService | None = None,
        documents: DocumentLibrary | None = None,
    ) -> None:
        self.rag = rag
        self.memory = memory
        self.tools = tools
        self.llm = llm or LLMClient()
        self.skills = skills
        self.documents = documents
        self.snapshots: list[dict] = []
        self._cancel = asyncio.Event()

    def cancel(self) -> None:
        self._cancel.set()

    async def process(self, user_id: str, query: str, use_rag: bool = False) -> AgentResponse:
        self._cancel = asyncio.Event()
        user_id = str(user_id)
        self.memory.add_message(user_id, "user", query)
        preference = self.memory.state(user_id)["preference"]
        extracted = ""
        if preference:
            extracted = "；".join(f"{key}={value}" for key, value in preference.items())

        if use_rag:
            mode = "rag_agent" if self._needs_report(query) else "rag"
            if mode == "rag_agent":
                answer, results, steps = await self._rag_agent(user_id, query)
            else:
                answer, raw = self.rag.query(query)
                results, steps = serialize_results(raw), []
            response = self._response(user_id, query, answer, mode, steps=steps, search_results=results, extracted=extracted)
        else:
            response = await self._react(user_id, query, extracted)

        self.memory.add_message(user_id, "assistant", response.answer)
        if (len(query) >= 12 or extracted) and not response.interrupted:
            self.memory.store_long_term(user_id, query, 0.5, "conversation")
        self._snapshot(query, response)
        return response

    async def stream(self, user_id: str, query: str, use_rag: bool = False) -> AsyncIterator[tuple[str, dict]]:
        response = await self.process(user_id, query, use_rag)
        yield "route", {"mode": response.mode}
        if response.extracted_info:
            yield "memory", {"extracted_info": response.extracted_info}
        for step in response.steps:
            yield "step", step
        if response.tool_call:
            yield "tool_call", response.tool_call
        if response.search_results:
            yield "rag_result", {"search_results": response.search_results}
        for index in range(0, len(response.answer), 12):
            if self._cancel.is_set():
                response.interrupted = True
                break
            yield "token", {"content": response.answer[index:index + 12]}
            await asyncio.sleep(0)
        yield "done", {"answer": response.answer, "interrupted": response.interrupted}

    async def _react(self, user_id: str, query: str, extracted: str) -> AgentResponse:
        available = self.tools.all()
        if self.skills:
            available.update(self.skills.enabled_tools(user_id))
        selected = None
        lower = query.lower()
        if "search_web" in available and any(word in lower for word in ("搜索", "查询", "最新", "新闻")):
            selected = ("search_web", {"query": query})
        elif available:
            custom = [(name, tool) for name, tool in available.items() if name != "search_web"]
            if custom:
                name, tool = custom[0]
                required = next((item["name"] for item in tool.parameters if item.get("required")), "input")
                selected = (name, {required: query})
        if selected:
            name, params = selected
            async def execute_tool(_):
                if self.tools.get(name):
                    return await self.tools.call(name, params)
                registry = ToolRegistry()
                registry.register(available[name])
                return await registry.call(name, params)

            graph_result = await GraphRuntime(max_parallel=2, max_retries=2).execute([GraphNode("n1", execute_tool)])
            node_result = graph_result.results["n1"]
            if node_result.status != "done":
                answer = await self.llm.chat(query, self._memory_prompt(user_id))
                return self._response(user_id, query, answer, "react", extracted=extracted)
            call = node_result.value
            steps = [
                {"type": "Thought", "content": f"调用工具 {name}"},
                {"type": "Action", "content": name, "params": params},
                {"type": "Observation", "content": call["tool_result"]},
            ]
            answer = await self.llm.chat(f"用户问题：{query}\n工具结果：{call['tool_result']}", "根据工具结果简洁回答。")
            steps.append({"type": "Final Answer", "content": answer})
            return self._response(user_id, query, answer, "react", steps=steps, tool_call=call, extracted=extracted)
        prompt = self._memory_prompt(user_id)
        answer = await self.llm.chat(query, prompt)
        return self._response(user_id, query, answer, "react", extracted=extracted)

    async def _rag_agent(self, user_id: str, query: str) -> tuple[str, list[dict], list[dict]]:
        raw_answer, raw_results = self.rag.query(query)
        results = serialize_results(raw_results)
        research = raw_answer
        report = await self.llm.chat(f"任务：{query}\n研究材料：{research}", "生成结构清晰的 Markdown 报告。")
        review = await self.llm.chat(report, "审查报告的事实、结构和风险，给出简短意见。")
        steps = [
            {"type": "Action", "content": "research_agent"},
            {"type": "Observation", "content": research},
            {"type": "Action", "content": "writer_agent"},
            {"type": "Observation", "content": report},
            {"type": "Action", "content": "review_agent"},
            {"type": "Observation", "content": review},
        ]
        if self.documents and any(word in query for word in ("保存", "文档", "报告")):
            saved = self.documents.write({
                "title": query[:80], "doc_type": "report", "source": "agent_generated",
                "created_by": user_id, "content_md": report, "summary": review,
                "ingest_to_rag": True,
            })
            steps.append({"type": "Action", "content": "doc_agent", "params": {"document_id": saved["document"]["id"]}})
        return report, results, steps

    def _response(self, user_id: str, query: str, answer: str, mode: str, **kwargs) -> AgentResponse:
        state = self.memory.state(user_id)
        if "extracted" in kwargs:
            kwargs["extracted_info"] = kwargs.pop("extracted")
        return AgentResponse(
            query=query, answer=answer, mode=mode,
            short_term_count=len(state["short_term"]), long_term_count=len(state["long_term"]),
            preferences=state["preference"], **kwargs,
        )

    def _memory_prompt(self, user_id: str) -> str:
        state = self.memory.state(user_id)
        prefs = "；".join(f"{key}={value}" for key, value in state["preference"].items())
        recalled = self.memory.recall(user_id, " ".join(item["content"] for item in state["short_term"][-2:]), 3)
        memories = "\n".join(item["content"] for item in recalled)
        return f"你是简洁的 AI 助手。\n用户偏好：{prefs}\n相关记忆：{memories}"

    def _snapshot(self, query: str, response: AgentResponse) -> None:
        self.snapshots.append({
            "state": {"task_id": str(uuid4()), "query": query, "status": "completed", "phase": "done", "steps": response.steps, "current_step": len(response.steps), "result": response.answer},
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        })

    @staticmethod
    def _needs_report(query: str) -> bool:
        return any(word in query for word in ("报告", "方案", "总结", "调研", "研究", "分析", "文档"))
