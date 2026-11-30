import asyncio

from app.services.graph_runtime import GraphNode, GraphRuntime


def test_graph_runs_independent_nodes_in_parallel_and_respects_dependencies():
    order = []

    async def run(name, delay=0):
        order.append("start:" + name)
        await asyncio.sleep(delay)
        order.append("done:" + name)
        return name

    nodes = [
        GraphNode("a", lambda _: run("a", 0.01)),
        GraphNode("b", lambda _: run("b", 0.01)),
        GraphNode("c", lambda _: run("c"), depends_on=["a", "b"]),
    ]
    result = asyncio.run(GraphRuntime(max_parallel=2).execute(nodes))
    assert result.status == "completed"
    assert order.index("start:b") < order.index("done:a")
    assert order.index("start:c") > order.index("done:a")
    assert order.index("start:c") > order.index("done:b")


def test_graph_retries_retryable_failure():
    attempts = 0

    async def flaky(_):
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise RuntimeError("temporary")
        return "ok"

    result = asyncio.run(GraphRuntime(max_retries=2).execute([GraphNode("a", flaky)]))
    assert result.results["a"].value == "ok"
    assert result.results["a"].retry_count == 1


def test_graph_replan_can_add_recovery_node():
    async def failed(_):
        raise ValueError("bad plan")

    async def recovery(_):
        return "recovered"

    async def replan(failures, results):
        return [GraphNode("recovery", recovery)] if failures else []

    result = asyncio.run(GraphRuntime(max_retries=0, replan=replan).execute([GraphNode("broken", failed)]))
    assert result.results["recovery"].value == "recovered"
    assert result.status == "completed_with_recovery"
