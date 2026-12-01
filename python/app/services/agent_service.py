"""统一 Agent 调度：计划、检索、记忆、工具和运行生命周期。"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator
from uuid import uuid4

from app.core.metrics import METRICS
from app.core.tracing import bind_trace, log_event, reset_trace
from app.services.document_service import DocumentLibrary
from app.services.graph_runtime import GraphNode, GraphRuntime, NodeResult
from app.services.llm_service import LLMClient
from app.services.memory_service import MemoryService
from app.services.planner import Plan, Planner
from app.services.rag_service import RAGEngine, serialize_results
from app.services.rag_stages import CitationVerifier
from app.services.skill_service import SkillService
from app.services.tool_service import ToolContext, ToolRegistry


logger = logging.getLogger(__name__)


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
        documents: DocumentLibrary | None = None,
        runs=None,
        graph_settings: dict | None = None,
        rag_settings: dict | None = None,
        planner: Planner | None = None,
    ) -> None:
        """绑定对话所需的检索、记忆、工具、模型和运行仓储。"""
        self.rag = rag
        self.memory = memory
        self.tools = tools
        self.llm = llm or LLMClient()
        self.skills = skills
        self.documents = documents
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
                      _streaming: bool = False, request_id: str = "") -> AgentResponse:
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
                    self._process_run(user_id, query, use_rag, run_id, run[1]), timeout=timeout_seconds,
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
                    self._commit_response(user_id, query, response)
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
                           cancelled: asyncio.Event) -> AgentResponse:
        """生成计划并执行，最后检查取消状态和人工审批。"""
        history = list(self.memory.state(user_id)["short_term"])
        plan = await self.planner.build(query, use_rag, history)
        self.runs.save_plan(run_id, user_id, plan.to_dict())
        self.runs.record_event(run_id, "plan.created", {"planner": plan.planner, "steps": len(plan.steps)}, user_id=user_id)

        # 先记录用户消息，使本轮偏好提取和上下文组装能看到最新输入。
        self.memory.add_message(user_id, "user", query)
        preference = self.memory.state(user_id)["preference"]
        extracted = "；".join(f"{key}={value}" for key, value in preference.items()) if preference else ""

        if use_rag:
            answer, results, steps, plan_status = await self._execute_plan(plan, user_id, query, run_id, history, cancelled)
            mode = "rag_agent" if self._needs_report(query) else "rag"
            response = self._response(user_id, query, answer, mode, steps=steps,
                                      search_results=results, extracted=extracted, plan=plan.to_dict())
            pending = self._pending_approval(run_id, user_id)
            if pending:
                response.status = "waiting_approval"
                response.pending_approval = pending
            elif plan_status in {"failed", "partial"}: 
                response.status = "failed"
        else:
            response = await self._react(user_id, query, extracted, run_id, cancelled)
            response.plan = plan.to_dict()
        response.run_id = run_id
        response.interrupted = cancelled.is_set()
        if response.interrupted:
            response.status = "cancelled"
        return response

    def _commit_response(self, user_id: str, query: str, response: AgentResponse) -> None:
        """在运行成功结束时提交助手消息、长期记忆和快照。"""
        self.memory.add_message(user_id, "assistant", response.answer)
        if len(query) >= 12 or response.extracted_info:
            self.memory.store_long_term(user_id, query, 0.5, "conversation", source=f"chat:{response.run_id}")
        self._snapshot(query, response, user_id)
        self.runs.record_event(response.run_id, "run.completed", {"mode": response.mode}, user_id=user_id)
        METRICS.inc("agi_runs_total", status="completed")

    async def _execute_plan(self, plan: Plan, user_id: str, query: str, run_id: str,
                            history: list[dict], cancelled: asyncio.Event,
                            completed_steps: dict[str, Any] | None = None,
                            approval_token: str = "") -> tuple[str, list[dict], list[dict], str]:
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
                        return await self._grounded_answer(query, research["results"])
                    return "知识库中未找到可引用的依据。"
                material = _as_text(next(iter(inputs.values()), ""))
                return await self.llm.chat(f"任务：{query}\n材料：{material}", "生成结构清晰、可核对的 Markdown 报告。")
            if step.action == "review":
                return await self.llm.chat(_as_text(next(iter(inputs.values()), "")), "审查事实、结构和风险，给出简短意见。")
            if step.action == "summarize":
                return await self.llm.chat(f"请总结：{inputs}", "用三点以内总结，保持简洁。")
            if step.action == "answer":
                if "research" in inputs and isinstance(inputs["research"], dict) and inputs["research"].get("results"):
                    return await self._grounded_answer(query, inputs["research"]["results"])
                if "writer" in inputs:
                    return _as_text(inputs["writer"])
                return await self.llm.chat(query, self._memory_prompt(user_id))
            if step.action == "save_document":
                if self.documents is None:
                    raise RuntimeError("document library is not available")
                report = _as_text(next(iter(inputs.values()), ""))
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
            node_result = graph_result.results.get(step.id)
            if node_result is None:
                continue
            if node_result.status == "done" and node_result.value is not None:
                if step.action == "answer" or step.action == "generate" or step.action == "review":
                    answer = _as_text(node_result.value) if step.action != "review" else answer
                if step.action == "rag_search" and isinstance(node_result.value, dict):
                    search_results = node_result.value.get("results", [])
                steps.append({"type": "Action", "content": step.action, "node_id": step.id})
                steps.append({"type": "Observation", "content": _as_text(node_result.value)[:800], "node_id": step.id})
            else:
                steps.append({"type": "Error", "content": node_result.error, "node_id": step.id})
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

    async def _grounded_answer(self, query: str, results: list[dict]) -> str:
        """要求答案携带有效来源；无模型时返回可核对的证据摘录。"""
        evidence = [
            f"[{item['source']['chunk_id']}] (p.{item['source'].get('page', 1)}) {item['chunk']['content'][:1500]}"
            for item in results if item.get("source", {}).get("chunk_id")
        ]
        if not evidence:
            return "知识库中未找到可引用的依据。"
        if not self.llm.available:
            return "知识库依据：" + evidence[0]
        prompt = "只根据给定证据回答；每个结论后引用对应方括号来源编号。没有依据就回答‘依据不足’。"
        answer = await self.llm.chat(f"问题：{query}\n证据：\n" + "\n".join(evidence), prompt)
        allowed = {item["source"]["chunk_id"] for item in results}
        return self.citations.ensure(answer, allowed)

    async def stream(self, user_id: str, query: str, use_rag: bool = False, run_id: str | None = None) -> AsyncIterator[tuple[str, dict]]:
        """把统一响应拆成稳定的 SSE 事件序列。"""
        run_id = run_id or self.open_run(str(user_id))
        response = None
        finished = False
        emitted: list[str] = []
        heartbeat = asyncio.create_task(self._heartbeat(str(user_id), run_id))
        try:
            response = await self.process(user_id, query, use_rag, run_id=run_id, _streaming=True)
            yield "route", {"mode": response.mode, "run_id": run_id}
            if response.plan:
                yield "plan", response.plan
            if response.extracted_info:
                yield "memory", {"extracted_info": response.extracted_info}
            for step in response.steps:
                yield "step", step
            if response.tool_call:
                yield "tool_call", response.tool_call
            if response.search_results:
                yield "rag_result", {"search_results": response.search_results}
            for index in range(0, len(response.answer), 12):
                if self._runs[run_id][1].is_set():
                    response.interrupted = True
                    break
                token = response.answer[index:index + 12]
                emitted.append(token)
                yield "token", {"content": token}
                await asyncio.sleep(0)
            if self._runs[run_id][1].is_set():
                response.interrupted = True
            if not response.interrupted and response.status not in {"waiting_approval", "failed"}:
                self._commit_response(str(user_id), query, response)
            finished = True
            yield "done", {"answer": "".join(emitted), "interrupted": response.interrupted, "run_id": run_id,
                           "status": response.status, "pending_approval": response.pending_approval}
        except Exception:
            self.runs.finish(run_id, str(user_id), "failed")
            raise
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            if response is not None and response.status == "waiting_approval":
                self.runs.set_status(run_id, str(user_id), "waiting_approval")
            elif finished and response and response.status == "failed":
                self.runs.finish(run_id, str(user_id), "failed")
            elif finished and response and not response.interrupted:
                self.runs.finish(run_id, str(user_id), "completed")
            else:
                self.runs.finish(run_id, str(user_id), "cancelled")
            self._runs.pop(run_id, None)

    async def _react(self, user_id: str, query: str, extracted: str, run_id: str,
                     cancelled: asyncio.Event) -> AgentResponse:
        """选择可用工具执行 ReAct；工具失败时回退到直接对话。"""
        available = self.tools.all(user_id)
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
                """通过公共或用户 Skill 工具注册表执行调用。"""
                if self.tools.get(name):
                    return await self.tools.call(name, params, ToolContext(user_id=user_id, run_id=run_id,
                                                                           idempotency_key=f"{run_id}:{name}"))
                registry = ToolRegistry()
                registry.register(available[name])
                return await registry.call(name, params, ToolContext(user_id=user_id, run_id=run_id))

            # 工具统一交给图运行时执行，因此重试和错误状态与多步骤任务保持一致。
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

    def _memory_prompt(self, user_id: str) -> str:
        """组合用户偏好和相关长期记忆。"""
        state = self.memory.state(user_id)
        prefs = "；".join(f"{key}={value}" for key, value in state["preference"].items())
        recalled = self.memory.recall(user_id, " ".join(item["content"] for item in state["short_term"][-2:]), 3)
        memories = "\n".join(item["content"] for item in recalled)
        return f"你是简洁的 AI 助手。\n用户偏好：{prefs}\n相关记忆：{memories}"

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


def _with_approval(steps: list[dict], approval: dict | None) -> list[dict]:
    """把待审批信息附加到末尾，保持步骤结构稳定。"""
    if approval:
        steps = steps + [{"type": "ApprovalRequired", **approval}]
    return steps


def _default_runs():
    """延迟创建内存运行仓储，避免模块导入期额外依赖。"""
    from app.crud.runs import MemoryRunRepository

    return MemoryRunRepository()

