"""统一 Agent 调度：计划、检索、记忆、工具和运行生命周期。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from app.core.errors import ApprovalRequired
from app.core.metrics import METRICS
from app.core.tracing import bind_trace, reset_trace, span
from app.services.document_service import DocumentLibrary, PostgresDocumentLibrary
from app.services.graph_runtime import GraphNode, GraphRuntime, NodeResult
from app.services.llm_service import LLMClient
from app.services.memory_service import MemoryService
from app.services.planner import Plan, Planner
from app.services.rag_service import RAGEngine, serialize_results
from app.services.rag_stages import CitationVerifier
from app.services.skill_service import SkillService
from app.services.tool_service import ToolContext, ToolRegistry

logger = logging.getLogger(__name__)

EventSink = Callable[[str, dict], Awaitable[None]]
TokenSink = Callable[[str], Awaitable[None]]


@dataclass
class AgentResponse:
    """保存一次 Agent 请求的结果、计划和执行轨迹。"""
    query: str
    answer: str
    mode: str
    run_id: str = ""
    status: str = "completed"
    plan: dict | None = None
    steps: list[dict] = field(default_factory=list)
    tool_call: dict | None = None
    search_results: list[dict] = field(default_factory=list)
    task: dict | None = None
    extracted_info: str = ""
    short_term_count: int = 0
    long_term_count: int = 0
    preferences: dict[str, str] = field(default_factory=dict)
    interrupted: bool = False
    pending_approval: dict | None = None
    rag_trace: dict | None = None

    def to_dict(self) -> dict:
        """转换为接口响应，并省略无内容的可选字段。"""
        value = asdict(self)
        return {key: item for key, item in value.items()
                if item not in (None, [], "", {}) or key in {"steps", "search_results", "extracted_info"}}


class Agent:
    """处理单次用户请求，并生成同步响应或与前端约定的流式事件。"""

    def __init__(
        self,
        rag: RAGEngine,
        memory: MemoryService,
        tools: ToolRegistry,
        llm: LLMClient | None = None,
        skills: SkillService | None = None,
        documents: DocumentLibrary | PostgresDocumentLibrary | None = None,
        runs=None,
        graph_settings: dict | None = None,
        rag_settings: dict | None = None,
        planner: Planner | None = None,
        conversations=None,
    ) -> None:
        """绑定对话所需的检索、记忆、工具、模型和运行仓储。"""
        self.rag = rag
        self.memory = memory
        self.tools = tools
        self.llm = llm or LLMClient()
        self.skills = skills
        self.documents = documents
        self.conversations = conversations
        self.runs = runs or _default_runs()
        self.graph_settings = graph_settings or {}
        self.rag_settings = rag_settings or {}
        self.planner = planner or Planner(
            llm=self.llm,
            max_steps=int(self.graph_settings.get("max_plan_steps", 8)),
            max_total_ms=int(self.graph_settings.get("max_total_ms", 120000)),
            mode=str(self.graph_settings.get("planner", "rule")),
            has_documents=documents is not None,
        )
        self.snapshots: list[dict] = []
        self._runs: dict[str, tuple[str, asyncio.Event]] = {}
        self.citations = CitationVerifier()

    def open_run(self, user_id: str, request_id: str = "") -> str:
        """为当前用户创建独立的运行标识和取消事件。"""
        run_id = str(uuid4())
        self.runs.create(run_id, str(user_id), request_id)
        self._runs[run_id] = (str(user_id), asyncio.Event())
        return run_id

    def cancel(self, user_id: str, run_id: str | None = None) -> bool:
        """只取消当前用户拥有的运行；未指定标识时要求唯一活跃运行。"""
        if run_id is None:
            owned = [key for key, (owner, _) in self._runs.items() if owner == str(user_id)]
            if len(owned) != 1:
                return False
            run_id = owned[0]
        run = self._runs.get(run_id)
        if run is None or run[0] != str(user_id):
            return False
        run[1].set()
        return True

    def abort_run(self, user_id: str, run_id: str) -> None:
        """在客户端断开时关闭仍处于活跃状态的运行；待审批任务保留以便恢复。"""
        record = self.runs.get(run_id, str(user_id))
        if record is not None and record.get("status") == "waiting_approval":
            self._runs.pop(run_id, None)
            return
        if self.cancel(user_id, run_id):
            self.runs.finish(run_id, str(user_id), "cancelled")
            self._runs.pop(run_id, None)

    async def _heartbeat(self, user_id: str, run_id: str) -> None:
        """定期刷新运行租期，进程崩溃后由仓储识别遗留任务。"""
        while run_id in self._runs:
            await asyncio.sleep(30)
            try:
                await asyncio.to_thread(self.runs.heartbeat, run_id, str(user_id))
            except Exception:
                logger.exception("运行心跳更新失败：%s", run_id)

    async def process(self, user_id: str, query: str, use_rag: bool = False, run_id: str | None = None,
                      _streaming: bool = False, request_id: str = "", conversation_id: str = "") -> AgentResponse:
        """执行完整请求；所有记忆读写都显式携带 user_id。"""
        user_id = str(user_id)
        owned_run = not _streaming
        run_id = run_id or self.open_run(user_id, request_id)
        run = self._runs.get(run_id)
        if run is None or run[0] != user_id:
            raise ValueError("run does not belong to user")
        token = bind_trace(request_id=request_id, run_id=run_id, user_id=user_id)
        heartbeat = asyncio.create_task(self._heartbeat(user_id, run_id)) if owned_run else None
        try:
            timeout_seconds = max(1, int(self.graph_settings.get("max_total_ms", 120000))) / 1000
            try:
                response = await asyncio.wait_for(
                    self._process_run(user_id, query, use_rag, run_id, run[1], conversation_id=conversation_id), timeout=timeout_seconds,
                )
            except TimeoutError:
                response = AgentResponse(
                    query=query, answer="任务执行超时，已保存运行记录，可检查步骤后重试。",
                    mode="timed_out", run_id=run_id, status="timed_out", interrupted=True,
                )
                self.runs.finish(run_id, user_id, "timed_out")
            if owned_run and response.status != "timed_out":
                if response.status == "waiting_approval":
                    self.runs.set_status(run_id, user_id, "waiting_approval")
                elif response.status == "failed":
                    self.runs.finish(run_id, user_id, "failed")
                    METRICS.inc("agi_runs_total", status="failed")
                elif not response.interrupted:
                    self._commit_response(user_id, query, response, conversation_id)
                    self.runs.finish(run_id, user_id, "completed")
                else:
                    self.runs.finish(run_id, user_id, "cancelled")
            return response
        except asyncio.CancelledError:
            self.runs.finish(run_id, user_id, "cancelled")
            raise
        except Exception:
            self.runs.finish(run_id, user_id, "failed")
            raise
        finally:
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if owned_run:
                self._runs.pop(run_id, None)
            reset_trace(token)

    async def _process_run(self, user_id: str, query: str, use_rag: bool, run_id: str,
                           cancelled: asyncio.Event, event_sink: EventSink | None = None,
                           token_sink: TokenSink | None = None, conversation_id: str = "") -> AgentResponse:
        """生成计划并执行，最后检查取消状态和人工审批。"""
        # 会话历史是服务端事实；没有会话时回退到进程内短期记忆。
        history = self._conversation_history(user_id, conversation_id) or list(self.memory.state(user_id)["short_term"])
        plan = await self.planner.build(query, use_rag, history)
        self.runs.save_plan(run_id, user_id, plan.to_dict())
        self.runs.record_event(run_id, "plan.created", {"planner": plan.planner, "steps": len(plan.steps)}, user_id=user_id)

        mode = "rag_agent" if use_rag and self._needs_report(query) else ("rag" if use_rag else "react")
        if event_sink is not None:
            # 计划和路由在真正执行前发出，客户端可以先渲染步骤骨架再接收 token。
            await event_sink("route", {"mode": mode, "run_id": run_id})
            await event_sink("plan", plan.to_dict())

        # 先记录用户消息，使本轮偏好提取和上下文组装能看到最新输入。
        self.memory.add_message(user_id, "user", query)
        self._persist_message(user_id, conversation_id, "user", query, run_id, mode)
        preference = self.memory.state(user_id)["preference"]
        extracted = "；".join(f"{key}={value}" for key, value in preference.items()) if preference else ""

        if use_rag:
            answer, results, steps, plan_status = await self._execute_plan(
                plan, user_id, query, run_id, history, cancelled,
                event_sink=event_sink, token_sink=token_sink,
            )
            response = self._response(user_id, query, answer, mode, steps=steps,
                                      search_results=results, extracted=extracted, plan=plan.to_dict())
            pending = self._pending_approval(run_id, user_id)
            if pending:
                response.status = "waiting_approval"
                response.pending_approval = pending
            elif plan_status in {"failed", "partial"}:
                response.status = "failed"
        else:
            response = await self._react(user_id, query, extracted, run_id, cancelled,
                                         token_sink=token_sink, history=history)
            response.plan = plan.to_dict()
        response.run_id = run_id
        response.interrupted = cancelled.is_set()
        if response.interrupted:
            response.status = "cancelled"
        return response

    def _commit_response(self, user_id: str, query: str, response: AgentResponse,
                         conversation_id: str = "") -> None:
        """在运行成功结束时提交助手消息、结构化用户记忆和快照。"""
        self.memory.add_message(user_id, "assistant", response.answer)
        self._persist_message(user_id, conversation_id, "assistant", response.answer,
                              response.run_id, response.mode)
        # 只从用户原话抽取事实/偏好/约束，绝不把问题原文当长期记忆。
        try:
            self.memory.remember_user_message(user_id, query, source=f"chat:{response.run_id}")
        except Exception:
            # 记忆写入失败不能吞掉已经生成的回答。
            logger.warning("长期记忆写入失败，保留回答与运行记录", exc_info=True)
        self._snapshot(query, response, user_id)
        self.runs.record_event(response.run_id, "run.completed", {"mode": response.mode}, user_id=user_id)
        METRICS.inc("agi_runs_total", status="completed")

    def _conversation_history(self, user_id: str, conversation_id: str) -> list[dict]:
        """读取最近 10 条服务端消息，转成模型可直接使用的对话历史。"""
        if not self.conversations or not conversation_id:
            return []
        try:
            messages = self.conversations.messages(str(user_id), conversation_id, limit=10)
        except Exception:
            logger.warning("会话历史读取失败，回退到短期记忆", exc_info=True)
            return []
        return [{"role": item["role"], "content": item["content"]} for item in messages]

    def _persist_message(self, user_id: str, conversation_id: str, role: str,
                         content: str, run_id: str, mode: str) -> None:
        """把消息落到服务端；没有会话或存储故障时不影响回答本身。"""
        if not self.conversations or not conversation_id:
            return
        try:
            self.conversations.append(str(user_id), conversation_id, role, content, run_id, mode)
            if role == "user":
                self.conversations.autotitle(str(user_id), conversation_id, content)
        except Exception:
            logger.warning("会话消息持久化失败", exc_info=True)

    async def _execute_plan(self, plan: Plan, user_id: str, query: str, run_id: str,
                            history: list[dict], cancelled: asyncio.Event,
                            completed_steps: dict[str, Any] | None = None,
                            approval_token: str = "",
                            event_sink: EventSink | None = None,
                            token_sink: TokenSink | None = None) -> tuple[str, list[dict], list[dict], str]:
        """把结构化计划映射为图节点，逐节点记录步骤并支持断点续跑。"""
        completed_steps = completed_steps or {}
        results: dict[str, NodeResult] = {
            node_id: NodeResult("done", value=value) for node_id, value in completed_steps.items()
        }
        nodes: list[GraphNode] = []

        async def dispatch(step, inputs: dict[str, Any], token: str) -> Any:
            """按动作类型执行计划步骤。"""
            if step.action == "rag_search":
                return await self._research(step, user_id, history)
            if step.action == "generate":
                if step.params.get("grounded") and isinstance(inputs.get("research"), dict):
                    research = inputs["research"]
                    if research.get("results"):
                        return await self._grounded_answer(query, research["results"], token_sink=token_sink)
                    return "知识库中未找到可引用的依据。"
                material = _as_text(next(iter(inputs.values()), ""))
                return await self.llm.chat(f"任务：{query}\n材料：{material}", "生成结构清晰、可核对的 Markdown 报告。")
            if step.action == "review":
                return await self.llm.chat(_as_text(next(iter(inputs.values()), "")), "审查事实、结构和风险，给出简短意见。")
            if step.action == "summarize":
                return await self.llm.chat(f"请总结：{inputs}", "用三点以内总结，保持简洁。")
            if step.action == "answer":
                # 报告链路：answer 必须读取 review/writer，避免重复生成和“审查不生效”。
                if "review" in inputs and "writer" in inputs:
                    return await self._final_report_answer(
                        query, _as_text(inputs["writer"]), _as_text(inputs["review"]), token_sink=token_sink,
                    )
                if "writer" in inputs:
                    return _as_text(inputs["writer"])
                if "research" in inputs and isinstance(inputs["research"], dict) and inputs["research"].get("results"):
                    return await self._grounded_answer(query, inputs["research"]["results"], token_sink=token_sink)
                return await self._stream_chat(query, self._memory_prompt(user_id, history), token_sink=token_sink)
            if step.action == "save_document":
                if self.documents is None:
                    raise RuntimeError("document library is not available")
                # 优先保存 answer 产物；没有 answer 时才回退到首个输入。
                report = _as_text(inputs.get("answer", next(iter(inputs.values()), "")))
                saved = self.documents.write({
                    "title": str(step.params.get("title") or query[:80]), "doc_type": "report",
                    "source": "agent_generated", "created_by": user_id, "content_md": report,
                    "summary": "由 Agent 计划生成", "ingest_to_rag": True,
                })
                return {"document_id": saved["document"]["id"], "version_id": saved["version"]["id"]}
            if step.action == "tool_call":
                return await self._call_tool(step, user_id, run_id, token)
            raise ValueError(f"unsupported action: {step.action}")

        for step in plan.steps:
            if step.id in completed_steps:
                continue

            async def runner(inputs: dict[str, Any], _step=step) -> Any:
                """执行节点并在成功时立即落库，减少崩溃丢失的窗口。"""
                if cancelled.is_set():
                    raise asyncio.CancelledError()
                value = await dispatch(_step, inputs, approval_token)
                self.runs.record_step(
                    run_id, user_id, _step.id, "done", attempt=0,
                    idempotency_key=str(_step.params.get("idempotency_key", "")),
                    output=value,
                )
                if event_sink is not None:
                    await event_sink("step", {"type": "Action", "content": _step.action, "node_id": _step.id})
                    await event_sink("step", {
                        "type": "Observation", "content": _as_text(value)[:800], "node_id": _step.id,
                    })
                return value

            nodes.append(GraphNode(
                id=step.id, runner=runner, depends_on=step.depends_on,
                retryable=not step.side_effect, timeout_ms=step.timeout_ms,
            ))

        runtime = GraphRuntime(
            max_parallel=int(self.graph_settings.get("max_parallel", 2)),
            max_retries=int(self.graph_settings.get("max_retries", 2)),
            step_timeout_seconds=float(self.graph_settings.get("step_timeout_ms", 5000)) / 1000,
            max_nodes=int(self.graph_settings.get("max_plan_steps", 8)),
            on_event=self._node_event_recorder(run_id, user_id),
        )
        graph_result = await runtime.execute(nodes, initial_results=results)
        for node_id, node_result in graph_result.results.items():
            if node_id not in completed_steps and node_result.status != "done":
                self.runs.record_step(
                    run_id, user_id, node_id, node_result.status, attempt=node_result.retry_count,
                    error_class=node_result.error_class, duration_ms=node_result.duration_ms,
                    error=node_result.error,
                )

        # 汇总答案、检索证据和可视化步骤；人工审批时返回可恢复的运行。
        answer = ""
        search_results: list[dict] = []
        steps: list[dict] = []
        for step in plan.steps:
            result = graph_result.results.get(step.id)
            if result is None:
                continue
            if result.status == "done" and result.value is not None:
                if step.action == "answer" or step.action == "generate" or step.action == "review":
                    answer = _as_text(result.value) if step.action != "review" else answer
                if step.action == "rag_search" and isinstance(result.value, dict):
                    search_results = result.value.get("results", [])
                steps.append({"type": "Action", "content": step.action, "node_id": step.id})
                steps.append({"type": "Observation", "content": _as_text(result.value)[:800], "node_id": step.id})
            else:
                steps.append({"type": "Error", "content": result.error, "node_id": step.id})
        if not answer:
            answer = "计划中的回答步骤未产生结果，请查看运行步骤排查。"
        if graph_result.status == "waiting_approval":
            approval = self._pending_approval(run_id, user_id)
            return "该操作需要人工审批后继续执行。", search_results, _with_approval(steps, approval), "waiting_approval"
        return answer, search_results, steps, graph_result.status

    async def _research(self, step, user_id: str, history: list[dict]) -> dict:
        """执行检索阶段，返回上下文与可序列化证据。"""
        trace: dict = {}
        rewrite = bool((self.rag_settings.get("rewrite") or {}).get("enabled", False))
        rerank = bool((self.rag_settings.get("rerank") or {}).get("enabled", False))
        # 显式开关优先于配置，便于评估脚本做消融对比。
        rewrite = bool(step.params.get("rewrite", rewrite))
        rerank = bool(step.params.get("rerank", rerank))
        context, results = await self.rag.aquery(
            str(step.params.get("query") or ""), user_id=user_id, history=history,
            rewrite=rewrite, rerank=rerank, trace_out=trace,
        )
        METRICS.inc("agi_rag_queries_total", rewrite=str(rewrite), rerank=str(rerank))
        METRICS.inc("agi_rag_empty_results_total", value=1 if not results else 0)
        return {"answer": context, "results": serialize_results(results), "trace": trace}

    async def _call_tool(self, step, user_id: str, run_id: str, approval_token: str) -> dict:
        """通过统一工具执行层调用节点声明的工具。"""
        name = str(step.params.get("tool") or "")
        if not name:
            raise ValueError("tool_call step requires tool name")
        params = step.params.get("arguments") or {}
        if not isinstance(params, dict):
            raise ValueError("tool arguments must be an object")
        return await self.tools.call(name, params, ToolContext(
            user_id=user_id, run_id=run_id,
            idempotency_key=str(step.params.get("idempotency_key", "")),
            approval_token=approval_token,
        ))

    def _node_event_recorder(self, run_id: str, user_id: str):
        """构造图运行时事件回调，只记录元数据，不重复记录结果。"""
        async def record(event: dict) -> None:
            self.runs.record_event(run_id, str(event.get("event", "node")), event, user_id=user_id)
            if event.get("event") == "node_finished":
                METRICS.inc("agi_agent_steps_total", status=str(event.get("status", "")))
        return record

    async def _grounded_answer(self, query: str, results: list[dict],
                               token_sink: TokenSink | None = None) -> str:
        """要求答案携带有效来源；无模型时返回可核对的证据摘录。"""
        evidence = [
            f"[{item['source']['chunk_id']}] (p.{item['source'].get('page', 1)}) {item['chunk']['content'][:1500]}"
            for item in results if item.get("source", {}).get("chunk_id")
        ]
        if not evidence:
            return "知识库中未找到可引用的依据。"
        if not self.llm.available:
            answer = "知识库依据：" + evidence[0]
            return await self._stream_mock(answer, token_sink)
        prompt = "只根据给定证据回答；每个结论后引用对应方括号来源编号。没有依据就回答‘依据不足’。"
        answer = await self._stream_chat(
            f"问题：{query}\n证据：\n" + "\n".join(evidence), prompt, token_sink=token_sink,
        )
        allowed = {item["source"]["chunk_id"] for item in results}
        return self.citations.ensure(answer, allowed)

    async def _final_report_answer(self, query: str, writer: str, review: str,
                                   token_sink: TokenSink | None = None) -> str:
        """把 writer 与 review 一起交给模型生成最终版本，确保审查结果真正生效。"""
        material = f"初稿：\n{writer}\n\n审查意见：\n{review}"
        if not self.llm.available:
            answer = writer
            return await self._stream_mock(answer, token_sink)
        return await self._stream_chat(
            f"任务：{query}\n{_clip(material, 6000)}",
            "根据审查意见修订初稿；保留可核对来源，不要新增没有依据的结论。",
            token_sink=token_sink,
        )

    async def _stream_chat(self, user_message: str, system_prompt: str,
                           token_sink: TokenSink | None = None) -> str:
        """优先使用模型增量流；没有流接口时退回一次性 chat 并分块回放。"""
        if token_sink is None:
            return await self.llm.chat(user_message, system_prompt)
        stream = getattr(self.llm, "stream", None)
        if callable(stream):
            parts: list[str] = []
            iterator = stream(user_message, system_prompt)
            with span("llm.stream", model=str(getattr(self.llm, "model", ""))):
                try:
                    async for token in iterator:
                        if token:
                            parts.append(token)
                            await token_sink(token)
                finally:
                    # 取消/异常时显式关闭底层 async generator，触发 httpx 流的 aclose。
                    close = getattr(iterator, "aclose", None)
                    if callable(close):
                        await close()
            return "".join(parts)
        answer = await self.llm.chat(user_message, system_prompt)
        return await self._stream_mock(answer, token_sink)

    async def _stream_mock(self, answer: str, token_sink: TokenSink | None) -> str:
        """把非流式结果按固定窗口回放，保证 mock/回退路径也遵循 SSE 契约。"""
        if token_sink is None:
            return answer
        for index in range(0, len(answer), 12):
            await token_sink(answer[index:index + 12])
            await asyncio.sleep(0)
        return answer

    async def stream(self, user_id: str, query: str, use_rag: bool = False, run_id: str | None = None,
                     conversation_id: str = "") -> AsyncIterator[tuple[str, dict]]:
        """队列驱动的真流式：模型 token 一产生就转发，取消时取消生成任务。"""
        run_id = run_id or self.open_run(str(user_id))
        state = self._runs.get(run_id)
        if state is None or state[0] != str(user_id):
            raise ValueError("run does not belong to user")
        cancel_event = state[1]
        queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=128)
        emitted: list[str] = []
        final_response: AgentResponse | None = None

        async def token_sink(token: str) -> None:
            """把模型增量写入有界队列；取消时在下一个 token 边界中断生成。"""
            if cancel_event.is_set():
                raise asyncio.CancelledError()
            await queue.put(("token", {"content": token}))

        async def event_sink(name: str, payload: dict) -> None:
            """把计划/步骤事件送入同一个有序队列。"""
            await queue.put((name, payload))

        task = asyncio.create_task(self._stream_worker(
            str(user_id), query, use_rag, run_id, cancel_event, queue, token_sink, event_sink,
            conversation_id=conversation_id,
        ))
        cancel_waiter = asyncio.create_task(cancel_event.wait())
        try:
            while True:
                # 用户取消优先于队列事件；worker 只生成、不提交，避免取消后仍写 assistant 记忆。
                if cancel_event.is_set():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.runs.finish(run_id, str(user_id), "cancelled")
                    yield "done", {
                        "answer": "".join(emitted), "interrupted": True, "run_id": run_id,
                        "status": "cancelled", "pending_approval": None,
                    }
                    return
                get_task = asyncio.create_task(queue.get())
                finished, _ = await asyncio.wait(
                    {get_task, cancel_waiter, task}, return_when=asyncio.FIRST_COMPLETED,
                )
                if get_task in finished:
                    name, data = get_task.result()
                    if name == "__response__":
                        final_response = data.get("response")
                        continue
                    if name == "token":
                        emitted.append(str(data.get("content", "")))
                    if name == "done":
                        data = self._finalize_stream(user_id, query, run_id, data, final_response, cancel_event, conversation_id)
                    yield name, data
                    if name == "done":
                        return
                    continue

                # 队列暂时没有事件时，优先检查取消；否则等任务结束。
                get_task.cancel()
                await asyncio.gather(get_task, return_exceptions=True)
                if cancel_waiter in finished or cancel_event.is_set():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.runs.finish(run_id, str(user_id), "cancelled")
                    yield "done", {
                        "answer": "".join(emitted), "interrupted": True, "run_id": run_id,
                        "status": "cancelled", "pending_approval": None,
                    }
                    return
                if task in finished:
                    # 任务可能已经写入 done 事件但队列消费任务尚未被唤醒；先排空队列。
                    get_task.cancel()
                    await asyncio.gather(get_task, return_exceptions=True)
                    while True:
                        try:
                            name, data = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if name == "__response__":
                            final_response = data.get("response")
                            continue
                        if name == "token":
                            emitted.append(str(data.get("content", "")))
                        if name == "done":
                            data = self._finalize_stream(user_id, query, run_id, data, final_response, cancel_event)
                        yield name, data
                        if name == "done":
                            return
                    cancelled = task.cancelled() or cancel_event.is_set()
                    error = None
                    if not cancelled:
                        error = task.exception()
                        if error is not None:
                            logger.exception("stream worker failed: %s", error)
                    self.runs.finish(run_id, str(user_id), "cancelled" if cancelled else "failed")
                    yield "done", {
                        "answer": "".join(emitted), "interrupted": cancelled, "run_id": run_id,
                        "status": "cancelled" if cancelled else "failed", "pending_approval": None,
                        "error": None if cancelled else (str(error) if error else "stream ended unexpectedly"),
                    }
                    return
        finally:
            cancel_waiter.cancel()
            await asyncio.gather(cancel_waiter, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._runs.pop(run_id, None)

    def _finalize_stream(self, user_id: str, query: str, run_id: str, data: dict,
                         response: AgentResponse | None, cancel_event: asyncio.Event,
                         conversation_id: str = "") -> dict:
        """由 SSE 消费端提交成功结果；取消时绝不写 assistant 记忆。"""
        value = dict(data)
        if cancel_event.is_set() or value.get("status") == "cancelled" or value.get("interrupted"):
            self.runs.finish(run_id, user_id, "cancelled")
            value.update({"interrupted": True, "status": "cancelled"})
            return value
        if value.get("status") == "completed" and response is not None:
            self._commit_response(user_id, query, response, conversation_id)
            self.runs.finish(run_id, user_id, "completed")
        return value

    async def _stream_worker(self, user_id: str, query: str, use_rag: bool, run_id: str,
                             cancel_event: asyncio.Event, queue: asyncio.Queue,
                             token_sink: TokenSink, event_sink: EventSink,
                             conversation_id: str = "") -> None:
        """执行一次运行并把 token/步骤/完成事件写入队列。"""
        token = bind_trace(run_id=run_id, user_id=user_id)
        heartbeat = asyncio.create_task(self._heartbeat(user_id, run_id))
        try:
            timeout_seconds = max(1, int(self.graph_settings.get("max_total_ms", 120000))) / 1000
            try:
                response = await asyncio.wait_for(
                    self._process_run(
                        user_id, query, use_rag, run_id, cancel_event,
                        event_sink=event_sink, token_sink=token_sink, conversation_id=conversation_id,
                    ),
                    timeout=timeout_seconds,
                )
            except TimeoutError:
                response = AgentResponse(
                    query=query, answer="任务执行超时，已保存运行记录，可检查步骤后重试。",
                    mode="timed_out", run_id=run_id, status="timed_out", interrupted=True,
                )
                self.runs.finish(run_id, user_id, "timed_out")

            if response.extracted_info:
                await queue.put(("memory", {"extracted_info": response.extracted_info}))
            for step in response.steps:
                await queue.put(("step", step))
            if response.tool_call:
                await queue.put(("tool_call", response.tool_call))
            if response.search_results:
                await queue.put(("rag_result", {"search_results": response.search_results}))

            if response.status == "waiting_approval":
                self.runs.set_status(run_id, user_id, "waiting_approval")
            elif response.status == "failed":
                self.runs.finish(run_id, user_id, "failed")
            elif response.status == "timed_out":
                self.runs.finish(run_id, user_id, "timed_out")
            elif response.interrupted:
                self.runs.finish(run_id, user_id, "cancelled")
            else:
                # 成功结果不在 worker 里提交：SSE 消费端要能先观察到 cancel，
                # 再决定是否写入 assistant 记忆，避免“取消后仍提交”。
                await queue.put(("__response__", {"response": response}))

            await queue.put(("done", {
                "answer": response.answer, "interrupted": response.interrupted, "run_id": run_id,
                "status": response.status, "pending_approval": response.pending_approval,
            }))
        except asyncio.CancelledError:
            self.runs.finish(run_id, user_id, "cancelled")
            raise
        except Exception as error:
            logger.exception("流式运行失败：%s", run_id)
            self.runs.finish(run_id, user_id, "failed")
            await queue.put(("done", {
                "answer": "", "interrupted": False, "run_id": run_id,
                "status": "failed", "pending_approval": None, "error": str(error),
            }))
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            reset_trace(token)

    async def _react(self, user_id: str, query: str, extracted: str, run_id: str,
                     cancelled: asyncio.Event, token_sink: TokenSink | None = None,
                     history: list[dict] | None = None) -> AgentResponse:
        """执行 Thought→Action→Observation 循环；无模型或模型失配时才退回单次工具。"""
        available = self.tools.all(user_id)
        if self.skills:
            available.update(self.skills.enabled_tools(user_id))
        steps: list[dict] = []
        observations: list[str] = []
        call_history: list[dict] = []
        if self.llm.available and available:
            max_iterations = min(4, int(self.graph_settings.get("max_iterations", 5)))
            budget_ms = int(self.graph_settings.get("max_total_ms", 120000))
            started = time.monotonic()
            transcript = ""
            for index in range(max_iterations):
                if cancelled.is_set() or (time.monotonic() - started) * 1000 >= budget_ms:
                    break
                schemas = []
                for name, tool in available.items():
                    schemas.append({
                        "name": name, "description": tool.description,
                        "parameters": tool.parameters,
                    })
                with span("react.decision", iteration=str(index)):
                    raw = await self.llm.chat(
                        f"用户问题：{query}\n已执行观察：\n{transcript or '无'}\n"
                        f"可用工具：{json.dumps(schemas, ensure_ascii=False)}",
                        "你是 ReAct 规划器。只输出 JSON："
                        '{"thought":"...","action":"工具名或 final","arguments":{...}}。'
                        "一次只选一个动作；证据足够时 action=final。不要编造工具结果。",
                        fast=True,
                    )
                decision = _extract_action(raw)
                if decision is None:
                    break
                thought = str(decision.get("thought", ""))[:300]
                action = str(decision.get("action", "")).strip()
                raw_arguments = decision.get("arguments")
                arguments: dict = raw_arguments if isinstance(raw_arguments, dict) else {}
                steps.append({"type": "Thought", "content": thought, "node_id": f"react-{index}"})
                if not action or action in {"final", "answer"}:
                    break
                if action not in available:
                    observation = f"未知工具：{action}"
                    observations.append(observation)
                    steps.append({"type": "Observation", "content": observation, "node_id": f"react-{index}"})
                    transcript += f"\nThought: {thought}\nAction: {action}\nObservation: {observation}"
                    continue
                steps.append({"type": "Action", "content": action, "params": arguments, "node_id": f"react-{index}"})
                try:
                    call = await asyncio.wait_for(
                        self._invoke_tool(action, arguments, available, user_id, run_id),
                        timeout=float(self.graph_settings.get("step_timeout_ms", 5000)) / 1000,
                    )
                    call_history.append(call)
                    observation = _clip(str(call.get("tool_result", "")), 4000)
                except ApprovalRequired:
                    return self._response(user_id, query, "该操作需要人工审批后继续执行。", "react",
                                          extracted=extracted, steps=steps, status="waiting_approval",
                                          pending_approval=self._pending_approval(run_id, user_id))
                except Exception as error:
                    observation = f"工具执行失败：{error}"
                observations.append(observation)
                steps.append({"type": "Observation", "content": observation, "node_id": f"react-{index}"})
                transcript += f"\nThought: {thought}\nAction: {action}\nArguments: {json.dumps(arguments, ensure_ascii=False)}\nObservation: {observation}"
            if call_history:
                answer = await self._stream_chat(
                    f"用户问题：{query}\n执行轨迹：{_clip(transcript, 6000)}",
                    "根据工具观察简洁回答；不确定时说明缺少什么证据。", token_sink=token_sink,
                )
                steps.append({"type": "Final Answer", "content": answer})
                return self._response(user_id, query, answer, "react", steps=steps,
                                      tool_call=call_history[-1], extracted=extracted)

        # 无模型时保留确定性单工具路径，避免本地演示完全失去工具能力。
        selected = self._heuristic_tool(query, available)
        if selected:
            name, params = selected
            async def execute_tool(_):
                """通过公共或用户 Skill 工具注册表执行调用。"""
                return await self._invoke_tool(name, params, available, user_id, run_id)

            graph_result = await GraphRuntime(
                max_parallel=2,
                max_retries=int(self.graph_settings.get("max_retries", 2)),
                step_timeout_seconds=float(self.graph_settings.get("step_timeout_ms", 5000)) / 1000,
                max_nodes=int(self.graph_settings.get("max_iterations", 5)),
            ).execute([GraphNode("n1", execute_tool, retryable=available[name].retryable,
                                 timeout_ms=int(self.graph_settings.get("step_timeout_ms", 5000)))])
            node_result = graph_result.results["n1"]
            self.runs.record_step(run_id, user_id, "n1", node_result.status, attempt=node_result.retry_count,
                                  error_class=node_result.error_class, duration_ms=node_result.duration_ms,
                                  output=node_result.value, error=node_result.error)
            if node_result.status != "done":
                if node_result.status == "waiting_approval":
                    return self._response(user_id, query, "该操作需要人工审批后继续执行。", "react",
                                          extracted=extracted, status="waiting_approval",
                                          pending_approval=self._pending_approval(run_id, user_id))
                answer = await self._stream_chat(query, self._memory_prompt(user_id), token_sink=token_sink)
                return self._response(user_id, query, answer, "react", extracted=extracted)
            call = node_result.value
            steps = [
                {"type": "Thought", "content": f"调用工具 {name}"},
                {"type": "Action", "content": name, "params": params},
                {"type": "Observation", "content": call["tool_result"]},
            ]
            answer = await self._stream_chat(
                f"用户问题：{query}\n工具结果：{_clip(call['tool_result'], 4000)}",
                "根据工具结果简洁回答。", token_sink=token_sink,
            )
            steps.append({"type": "Final Answer", "content": answer})
            return self._response(user_id, query, answer, "react", steps=steps, tool_call=call, extracted=extracted)
        prompt = self._memory_prompt(user_id, history)
        answer = await self._stream_chat(query, prompt, token_sink=token_sink)
        return self._response(user_id, query, answer, "react", extracted=extracted)

    def _heuristic_tool(self, query: str, available: dict) -> tuple[str, dict] | None:
        """无模型时按关键词选择一个工具，作为真实 ReAct 的降级路径。"""
        lower = query.lower()
        if "search_web" in available and any(word in lower for word in ("搜索", "查询", "最新", "新闻")):
            return "search_web", {"query": query}
        custom = [(name, tool) for name, tool in available.items() if name != "search_web"]
        if not custom:
            return None
        name, tool = custom[0]
        required = next((item["name"] for item in tool.parameters if item.get("required")), "input")
        return name, {required: query}

    async def _invoke_tool(self, name: str, params: dict, available: dict,
                           user_id: str, run_id: str) -> dict:
        """统一调用全局工具或用户 Skill 工具。"""
        context = ToolContext(user_id=user_id, run_id=run_id,
                              idempotency_key=f"{run_id}:{name}:{hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]}")
        if self.tools.get(name):
            return await self.tools.call(name, params, context)
        registry = ToolRegistry()
        registry.register(available[name])
        return await registry.call(name, params, context)

    def _response(self, user_id: str, query: str, answer: str, mode: str, **kwargs) -> AgentResponse:
        """补充记忆统计并构造统一响应。"""
        state = self.memory.state(user_id)
        if "extracted" in kwargs:
            kwargs["extracted_info"] = kwargs.pop("extracted")
        return AgentResponse(
            query=query, answer=answer, mode=mode,
            short_term_count=len(state["short_term"]), long_term_count=len(state["long_term"]),
            preferences=state["preference"], **kwargs,
        )

    def _memory_prompt(self, user_id: str, history: list[dict] | None = None) -> str:
        """组合用户偏好、相关长期记忆和最近对话，保证跨轮指代可解析。"""
        state = self.memory.state(user_id)
        prefs = "；".join(f"{key}={value}" for key, value in state["preference"].items())
        recalled = self.memory.recall(user_id, " ".join(item["content"] for item in state["short_term"][-2:]), 3)
        memories = "\n".join(item["content"] for item in recalled)
        turns: list[str] = []
        for item in (history or [])[-6:]:
            role = "用户" if str(item.get("role")) == "user" else "助手"
            turns.append(f"{role}：{_clip(str(item.get('content', '')), 300)}")
        dialogue = "\n".join(turns)
        base = f"你是简洁的 AI 助手。\n用户偏好：{prefs}\n相关记忆：{memories}"
        if dialogue:
            return f"{base}\n最近对话：\n{dialogue}\n回答时结合最近对话，指代不明就先复述你的理解。"
        return base

    def _snapshot(self, query: str, response: AgentResponse, user_id: str) -> None:
        """保存本次任务的轻量运行快照，并写入运行仓储。"""
        snapshot = {
            "state": {"task_id": response.run_id or str(uuid4()), "query": query, "status": response.status,
                      "phase": "done", "steps": response.steps, "current_step": len(response.steps),
                      "result": response.answer},
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        self.snapshots.append(snapshot)
        if response.run_id:
            self.runs.save_snapshot(response.run_id, user_id, snapshot)

    def _pending_approval(self, run_id: str, user_id: str) -> dict | None:
        """从步骤记录中找出待审批工具，返回审批单信息。"""
        for row in reversed(self.runs.get_steps(run_id, user_id)):
            if row.get("status") == "waiting_approval" or row.get("error_class") == "approval_required":
                return {"node_id": row.get("node_id"), "error": row.get("error")}
        return None

    async def resume_run(self, user_id: str, run_id: str, approval_token: str = "") -> AgentResponse:
        """按已保存计划继续执行未完成节点，已成功节点不重复产生副作用。"""
        record = self.runs.get(run_id, str(user_id))
        if record is None:
            raise KeyError("run not found")
        if record["status"] in {"completed", "cancelled"}:
            raise ValueError(f"run is already {record['status']}")
        plan_data = self.runs.get_plan(run_id, str(user_id))
        if not plan_data:
            raise ValueError("run has no persisted plan")
        plan = Plan.model_validate(plan_data)
        steps = self.runs.get_steps(run_id, str(user_id))
        completed = {row["node_id"]: row.get("output") for row in steps if row.get("status") == "done"}
        if not self.runs.reopen(run_id, str(user_id)):
            raise ValueError("run cannot be resumed in its current state")
        self._runs[run_id] = (str(user_id), asyncio.Event())
        run_event = self._runs[run_id][1]
        token = bind_trace(run_id=run_id, user_id=str(user_id))
        try:
            context, results, plan_steps, plan_status = await self._execute_plan(
                plan, str(user_id), plan.goal, run_id, list(self.memory.state(user_id)["short_term"]),
                run_event, completed_steps=completed, approval_token=approval_token,
            )
            response = self._response(str(user_id), plan.goal, context, "resume", steps=plan_steps,
                                      search_results=results, plan=plan.to_dict())
            response.run_id = run_id
            pending = self._pending_approval(run_id, str(user_id))
            if pending:
                response.status = "waiting_approval"
                response.pending_approval = pending
                self.runs.set_status(run_id, str(user_id), "waiting_approval")
            elif plan_status in {"failed", "partial"}: 
                response.status = "failed"
                self.runs.finish(run_id, str(user_id), "failed")
            else:
                self.runs.finish(run_id, str(user_id), "completed")
                self._commit_response(str(user_id), plan.goal, response)
            return response
        except Exception:
            self.runs.finish(run_id, str(user_id), "failed")
            raise
        finally:
            self._runs.pop(run_id, None)
            reset_trace(token)

    @staticmethod
    def _needs_report(query: str) -> bool:
        """判断请求是否需要报告型多阶段处理。"""
        return any(word in query for word in ("报告", "方案", "总结", "调研", "研究", "分析", "文档"))


def _as_text(value: Any) -> str:
    """把节点结果转换为可读文本。"""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("answer", "content", "tool_result", "document_id"):
            if value.get(key) is not None:
                return str(value[key])
    return str(value)


def _clip(text: str, limit: int) -> str:
    """按字符数截断模型上下文，避免单次请求无限膨胀。"""
    value = str(text)
    return value if len(value) <= limit else value[:limit] + "\n...[已截断]"


def _extract_action(raw: str) -> dict | None:
    """从模型输出中提取 ReAct JSON，容忍代码块和前后说明。"""
    text = str(raw).strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    if "action" not in value and "thought" not in value:
        return None
    return value


def _with_approval(steps: list[dict], approval: dict | None) -> list[dict]:
    """把待审批信息附加到末尾，保持步骤结构稳定。"""
    if approval:
        steps = steps + [{"type": "ApprovalRequired", **approval}]
    return steps


def _default_runs():
    """延迟创建内存运行仓储，避免模块导入期额外依赖。"""
    from app.crud.runs import MemoryRunRepository

    return MemoryRunRepository()

