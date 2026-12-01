import asyncio
import socket

import pytest

from app.services.tool_service import Tool, ToolRegistry, _PinnedHTTPConnection, mcp_tool


def test_tool_parameters_reject_wrong_type_and_unknown_keys():
    registry = ToolRegistry()
    registry.register(Tool("echo", "回显", [{"name": "text", "type": "string", "required": True}], lambda value: value["text"]))

    with pytest.raises(ValueError, match="text"):
        asyncio.run(registry.call("echo", {"text": 1}))
    with pytest.raises(ValueError, match="unexpected"):
        asyncio.run(registry.call("echo", {"text": "ok", "unexpected": True}))


def test_remote_tool_requires_explicit_host_allowlist_and_rejects_private_targets():
    with pytest.raises(ValueError, match="private|本地|内网"):
        mcp_tool("local", "", "http://127.0.0.1:8080/tool", [])

    tool = mcp_tool("remote", "", "https://example.com/tool", [])
    with pytest.raises(PermissionError, match="allowlist|白名单"):
        asyncio.run(tool.execute({}))


def test_tool_timeout_is_bounded_and_reported():
    async def wait_forever(_):
        await asyncio.Event().wait()

    registry = ToolRegistry(timeout_seconds=0.01)
    registry.register(Tool("slow", "慢工具", [], wait_forever))
    with pytest.raises(TimeoutError):
        asyncio.run(registry.call("slow", {}))


def test_remote_connection_uses_checked_ip_without_second_dns_lookup(monkeypatch):
    called = []

    def fake_connect(address, timeout=None, source_address=None):
        called.append(address)
        return object()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    connection = _PinnedHTTPConnection("example.com", 80, "93.184.215.14", timeout=5)
    connection.connect()

    assert called == [("93.184.215.14", 80)]
