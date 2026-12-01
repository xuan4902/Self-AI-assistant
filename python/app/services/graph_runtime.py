"""任务图运行时：按依赖调度节点，并处理并发、重试、竞速和重新规划。"""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.core.errors import ApprovalRequired, RateLimitExceeded, ToolUnavailable


Runner = Callable[[dict[str, Any]], Awaitable[Any]]
EventSink = Callable[[dict[str, Any]], Any]


@dataclass
class GraphNode:
    """描述任务节点、依赖关系和竞速分组。"""
    id: str
    runner: Runner
    depends_on: list[str] = field(default_factory=list)
    race_group: str = ""
    retryable: bool = True
    timeout_ms: int | None = None


@dataclass
class NodeResult:
    """保存节点状态、结果、重试次数和错误分类。"""
    status: str
    value: Any = None
    error: str = ""
    retry_count: int = 0
    error_class: str = ""
    duration_ms: float = 0.0


@dataclass
class GraphResult:
    """汇总任务图状态和所有节点结果。"""
    status: str
    results: dict[str, NodeResult]


class GraphRuntime:
    """执行一组有向依赖节点；节点失败不会让无关分支丢失结果。"""
    def __init__(self, max_parallel: int = 2, max_retries: int = 3, replan=None,
                 step_timeout_seconds: float = 5.0, max_nodes: int = 8,
                 on_event: EventSink | None = None) -> None:
        """设置并发上限、重试次数、事件回调和重新规划函数。"""
        if step_timeout_seconds <= 0 or max_nodes < 1:
            raise ValueError("graph budget must be positive")
        self.max_parallel = max(1, max_parallel)
        self.max_retries = max(0, max_retries)
        self.replan = replan
        self.step_timeout_seconds = step_timeout_seconds
        self.max_nodes = max_nodes
        self.on_event = on_event

    async def execute(self, nodes: list[GraphNode],
                      initial_results: dict[str, NodeResult] | None = None) -> GraphResult:
        """持续取出依赖已满足的节点，直到全部完成或被判定为阻塞。"""
        if len(nodes) > self.max_nodes or len({node.id for node in nodes}) != len(nodes):
            raise ValueError("graph node budget exceeded or duplicate node id")
        results: dict[str, NodeResult] = dict(initial_results or {})
        pending = {node.id: node for node in nodes if node.id not in results}
        recovered = False
        while pending:
            # ready 可以并发执行；依赖失败的节点无需等待，直接标记为 blocked。
            ready = [node for node in pending.values() if all(dep in results and results[dep].status == "done" for dep in node.depends_on)]
            impossible = [node for node in pending.values() if any(dep in results and results[dep].status != "done" for dep in node.depends_on)]
            for node in impossible:
                results[node.id] = NodeResult("blocked", error="dependency failed", error_class="dependency")
                pending.pop(node.id, None)
            if not ready:
                if pending:
                    for node in pending.values():
                        results[node.id] = NodeResult("blocked", error="cyclic or missing dependency", error_class="dependency")
                    pending.clear()
                break
            # 竞速组按“首个成功即取消同组其他节点”执行，其余节点按并发上限分批。
            race_groups: dict[str, list[GraphNode]] = {}
            normal: list[GraphNode] = []
            for node in ready:
                if node.race_group and sum(1 for item in ready if item.race_group == node.race_group) > 1:
                    race_groups.setdefault(node.race_group, []).append(node)
                else:
                    normal.append(node)
            for group in race_groups.values():
                await self._run_race(group, results)
                for node in group:
                    pending.pop(node.id, None)
            for offset in range(0, len(normal), self.max_parallel):
                batch = normal[offset:offset + self.max_parallel]
                batch_results = await asyncio.gather(*(self._run_node(node, results) for node in batch))
                for node, result in zip(batch, batch_results):
                    results[node.id] = result
                    pending.pop(node.id, None)
        failures = {node_id: result for node_id, result in results.items()
                    if result.status in {"failed", "blocked"}}
        # 重新规划只接收失败快照，已成功节点的结果继续保留。
        if failures and self.replan:
            additions = await self.replan(failures, results)
            if additions:
                if len(results) + len(additions) > self.max_nodes:
                    raise ValueError("graph recovery budget exceeded")
                recovery = await GraphRuntime(self.max_parallel, self.max_retries,
                                              step_timeout_seconds=self.step_timeout_seconds,
                                              max_nodes=self.max_nodes, on_event=self.on_event).execute(additions)
                results.update(recovery.results)
                recovered = any(result.status == "done" for result in recovery.results.values())
        waiting = any(result.status == "waiting_approval" for result in results.values())
        successful = any(result.status == "done" for result in results.values())
        if waiting:
            status = "waiting_approval"
        else:
            status = "completed_with_recovery" if recovered else ("completed" if not failures else ("partial" if successful else "failed"))
        return GraphResult(status, results)

    async def _run_race(self, nodes: list[GraphNode], prior: dict[str, NodeResult]) -> None:
        """同组节点同时启动，第一个成功结果胜出并取消其余节点。"""
        tasks = {asyncio.create_task(self._run_node(node, prior)): node for node in nodes}
        winner: GraphNode | None = None
        while tasks and winner is None:
            done, _ = await asyncio.wait(set(tasks), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                node = tasks.pop(task)
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    result = NodeResult("skipped", error="race lost", error_class="race")
                prior[node.id] = result
                if result.status == "done" and winner is None:
                    winner = node
            if winner is not None:
                for task, node in list(tasks.items()):
                    task.cancel()
                    prior[node.id] = NodeResult("skipped", error="race lost", error_class="race")
                await asyncio.gather(*tasks, return_exceptions=True)
                tasks.clear()
        # 防御性收尾：若所有节点都失败，等待剩余任务结束，避免悬挂协程。
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_node(self, node: GraphNode, prior: dict[str, NodeResult]) -> NodeResult:
        """执行单个节点，并按错误类别决定是否退避重试。"""
        inputs = {dep: prior[dep].value for dep in node.depends_on if dep in prior}
        retries = self.max_retries if node.retryable else 0
        timeout_seconds = (node.timeout_ms / 1000) if node.timeout_ms else self.step_timeout_seconds
        for attempt in range(retries + 1):
            started = time.perf_counter()
            await self._emit({"event": "node_started", "node_id": node.id, "attempt": attempt})
            try:
                value = await asyncio.wait_for(node.runner(inputs), timeout=timeout_seconds)
                result = NodeResult("done", value=value, retry_count=attempt,
                                    duration_ms=round((time.perf_counter() - started) * 1000, 3))
                await self._emit({"event": "node_finished", "node_id": node.id, "status": "done",
                                  "attempt": attempt, "duration_ms": result.duration_ms})
                return result
            except asyncio.CancelledError:
                result = NodeResult("interrupted", error="cancelled", retry_count=attempt,
                                    error_class="cancelled", duration_ms=round((time.perf_counter() - started) * 1000, 3))
                await self._emit({"event": "node_finished", "node_id": node.id, "status": "interrupted",
                                  "attempt": attempt, "duration_ms": result.duration_ms})
                return result
            except ApprovalRequired as error:
                result = NodeResult("waiting_approval", error=str(error), retry_count=attempt,
                                    error_class="approval_required", duration_ms=round((time.perf_counter() - started) * 1000, 3))
                await self._emit({"event": "node_finished", "node_id": node.id, "status": "waiting_approval",
                                  "attempt": attempt, "duration_ms": result.duration_ms})
                return result
            except TimeoutError:
                error_class = "timeout"
                if attempt >= retries:
                    result = NodeResult("failed", error="step timeout", retry_count=attempt, error_class=error_class,
                                        duration_ms=round((time.perf_counter() - started) * 1000, 3))
                    await self._emit({"event": "node_finished", "node_id": node.id, "status": "failed",
                                      "error_class": error_class, "attempt": attempt, "duration_ms": result.duration_ms})
                    return result
            except (PermissionError, RateLimitExceeded, ToolUnavailable) as error:
                result = NodeResult("failed", error=str(error), retry_count=attempt, error_class=type(error).__name__,
                                    duration_ms=round((time.perf_counter() - started) * 1000, 3))
                await self._emit({"event": "node_finished", "node_id": node.id, "status": "failed",
                                  "error_class": result.error_class, "attempt": attempt, "duration_ms": result.duration_ms})
                return result
            except Exception as error:
                error_class = type(error).__name__
                if attempt >= retries:
                    result = NodeResult("failed", error=str(error), retry_count=attempt, error_class=error_class,
                                        duration_ms=round((time.perf_counter() - started) * 1000, 3))
                    await self._emit({"event": "node_finished", "node_id": node.id, "status": "failed",
                                      "error_class": error_class, "attempt": attempt, "duration_ms": result.duration_ms})
                    return result
                await asyncio.sleep(min(0.05 * (2 ** attempt), 0.5))
        return NodeResult("failed", error="unreachable", error_class="unreachable")

    async def _emit(self, event: dict) -> None:
        """把节点事件交给可选回调；回调失败不得影响任务执行。"""
        if self.on_event is None:
            return
        try:
            value = self.on_event(event)
            if inspect.isawaitable(value):
                await value
        except Exception:
            pass
