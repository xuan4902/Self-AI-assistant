"""Dependency-aware Agent task graph runtime."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


Runner = Callable[[dict[str, Any]], Awaitable[Any]]


@dataclass
class GraphNode:
    id: str
    runner: Runner
    depends_on: list[str] = field(default_factory=list)
    race_group: str = ""


@dataclass
class NodeResult:
    status: str
    value: Any = None
    error: str = ""
    retry_count: int = 0


@dataclass
class GraphResult:
    status: str
    results: dict[str, NodeResult]


class GraphRuntime:
    def __init__(self, max_parallel: int = 2, max_retries: int = 3, replan=None) -> None:
        self.max_parallel = max(1, max_parallel)
        self.max_retries = max(0, max_retries)
        self.replan = replan

    async def execute(self, nodes: list[GraphNode]) -> GraphResult:
        pending = {node.id: node for node in nodes}
        results: dict[str, NodeResult] = {}
        recovered = False
        while pending:
            ready = [node for node in pending.values() if all(dep in results and results[dep].status == "done" for dep in node.depends_on)]
            impossible = [node for node in pending.values() if any(dep in results and results[dep].status != "done" for dep in node.depends_on)]
            for node in impossible:
                results[node.id] = NodeResult("blocked", error="dependency failed")
                pending.pop(node.id, None)
            if not ready:
                if pending:
                    for node in pending.values():
                        results[node.id] = NodeResult("blocked", error="cyclic or missing dependency")
                    pending.clear()
                break
            for offset in range(0, len(ready), self.max_parallel):
                batch = ready[offset:offset + self.max_parallel]
                batch_results = await asyncio.gather(*(self._run_node(node, results) for node in batch))
                race_winners: set[str] = set()
                for node, result in zip(batch, batch_results):
                    if node.race_group and node.race_group in race_winners:
                        results[node.id] = NodeResult("skipped", error="race lost")
                    else:
                        results[node.id] = result
                        if node.race_group and result.status == "done":
                            race_winners.add(node.race_group)
                    pending.pop(node.id, None)
        failures = {node_id: result for node_id, result in results.items() if result.status in {"failed", "blocked"}}
        if failures and self.replan:
            additions = await self.replan(failures, results)
            if additions:
                recovery = await GraphRuntime(self.max_parallel, self.max_retries).execute(additions)
                results.update(recovery.results)
                recovered = any(result.status == "done" for result in recovery.results.values())
        successful = any(result.status == "done" for result in results.values())
        status = "completed_with_recovery" if recovered else ("completed" if not failures else ("partial" if successful else "failed"))
        return GraphResult(status, results)

    async def _run_node(self, node: GraphNode, prior: dict[str, NodeResult]) -> NodeResult:
        inputs = {dep: prior[dep].value for dep in node.depends_on}
        for attempt in range(self.max_retries + 1):
            try:
                value = await node.runner(inputs)
                return NodeResult("done", value=value, retry_count=attempt)
            except asyncio.CancelledError:
                return NodeResult("interrupted", error="cancelled", retry_count=attempt)
            except Exception as error:
                if attempt >= self.max_retries:
                    return NodeResult("failed", error=str(error), retry_count=attempt)
                await asyncio.sleep(min(0.05 * (2 ** attempt), 0.5))
        return NodeResult("failed", error="unreachable")
