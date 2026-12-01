import asyncio

import pytest

from app.core.errors import ApprovalRequired, RateLimitExceeded, ToolUnavailable
from app.services.tool_audit import ToolAuditStore
from app.services.tool_service import Tool, ToolContext, ToolPolicy, ToolRegistry


def test_sensitive_tool_requires_approval_and_replays_with_token():
    audit = ToolAuditStore()
    registry = ToolRegistry(policy=ToolPolicy(approval=["write_doc"]), audit=audit)
    registry.register(Tool("write_doc", "写文档", [{"name": "text", "type": "string", "required": True}],
                           lambda params: "written:" + params["text"], requires_approval=True))
    context = ToolContext(user_id="u1", run_id="r1")

    with pytest.raises(ApprovalRequired) as error:
        asyncio.run(registry.call("write_doc", {"text": "hello"}, context))

    approval_id = error.value.approval_id
    assert audit.get_approval(approval_id)["status"] == "pending"
    assert audit.decide(approval_id, "other", True) is None
    assert audit.decide(approval_id, "u1", True)["status"] == "approved"

    result = asyncio.run(registry.call(
        "write_doc", {"text": "hello"},
        ToolContext(user_id="u1", run_id="r1", approval_token=approval_id),
    ))
    assert result["tool_result"] == "written:hello"


def test_idempotency_key_prevents_duplicate_side_effect():
    calls = {"count": 0}

    def execute(params):
        calls["count"] += 1
        return "created"

    audit = ToolAuditStore()
    registry = ToolRegistry(audit=audit)
    registry.register(Tool("create_task", "创建任务", [], execute, requires_approval=False))
    context = ToolContext(user_id="u1", idempotency_key="run-1:create_task")
    first = asyncio.run(registry.call("create_task", {}, context))
    second = asyncio.run(registry.call("create_task", {}, context))

    assert calls["count"] == 1
    assert second["replayed"] is True
    assert second["tool_result"] == first["tool_result"]


def test_tool_audit_stores_metadata_but_not_raw_parameters():
    audit = ToolAuditStore()
    registry = ToolRegistry(audit=audit)

    def execute(params):
        return "ok"

    registry.register(Tool("echo", "回显", [{"name": "secret", "type": "string"}], execute))
    asyncio.run(registry.call("echo", {"secret": "sk-live-123456"}, ToolContext(user_id="u1")))
    record = audit.list("u1")[0]

    assert record["status"] == "ok"
    assert "sk-live-123456" not in str(record)
    assert len(record["params_digest"]) == 16


def test_user_owner_isolation_hides_tool_from_other_users():
    registry = ToolRegistry()
    registry.register(Tool("private_tool", "私有", [], lambda params: "ok"), owner="u1")

    assert "private_tool" not in registry.all("u2")
    assert "private_tool" in registry.all("u1")
    with pytest.raises(PermissionError):
        asyncio.run(registry.call("private_tool", {}, ToolContext(user_id="u2")))


def test_parameter_constraints_reject_enum_and_length_violations():
    registry = ToolRegistry()
    registry.register(Tool("strict", "严格", [
        {"name": "mode", "type": "string", "enum": ["fast", "safe"], "required": True},
        {"name": "query", "type": "string", "max_length": 5},
    ], lambda params: "ok"))

    with pytest.raises(ValueError, match="enum"):
        asyncio.run(registry.call("strict", {"mode": "unknown"}))
    with pytest.raises(ValueError, match="too long"):
        asyncio.run(registry.call("strict", {"mode": "fast", "query": "123456"}))


def test_circuit_breaker_opens_after_consecutive_failures():
    async def broken(_):
        raise RuntimeError("remote down")

    registry = ToolRegistry(failure_threshold=2, cooldown_seconds=1)
    registry.register(Tool("broken", "故障工具", [], broken))

    for _ in range(2):
        with pytest.raises(RuntimeError):
            asyncio.run(registry.call("broken", {}, ToolContext(user_id="u1")))
    with pytest.raises(ToolUnavailable):
        asyncio.run(registry.call("broken", {}, ToolContext(user_id="u1")))


def test_tool_level_rate_limit_blocks_second_call():
    registry = ToolRegistry()
    registry.register(Tool("limited", "限流工具", [], lambda params: "ok", rate_limit_per_minute=1))

    asyncio.run(registry.call("limited", {}, ToolContext(user_id="u1")))
    with pytest.raises(RateLimitExceeded):
        asyncio.run(registry.call("limited", {}, ToolContext(user_id="u1")))
