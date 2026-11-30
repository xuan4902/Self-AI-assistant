"""Tool registry, Tavily search, HTTP MCP and command sandbox tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import httpx


@dataclass
class Tool:
    name: str
    description: str
    parameters: list[dict] = field(default_factory=list)
    execute: Callable[[dict], Any] | None = None
    is_mcp: bool = False

    def info(self) -> dict:
        result = {"name": self.name, "description": self.description}
        if self.is_mcp:
            result["is_mcp"] = True
        if self.parameters:
            result["params"] = self.parameters
        return result


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if not tool.name.strip():
            raise ValueError("tool name is required")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> dict[str, Tool]:
        return dict(self._tools)

    def infos(self) -> list[dict]:
        return [self._tools[name].info() for name in sorted(self._tools)]

    async def call(self, name: str, params: dict) -> dict:
        tool = self.get(name)
        if tool is None or tool.execute is None:
            raise KeyError(f"tool not found: {name}")
        for parameter in tool.parameters:
            if parameter.get("required") and parameter.get("name") not in params:
                raise ValueError(f"missing required parameter: {parameter['name']}")
        result = tool.execute(params)
        if inspect.isawaitable(result):
            result = await result
        return {"tool_name": name, "params": params, "tool_result": str(result)}


def mcp_tool(name: str, description: str, endpoint: str, params: list[dict]) -> Tool:
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("MCP endpoint must be an absolute HTTP(S) URL")

    async def execute(arguments: dict) -> str:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(endpoint, json={"name": name, "arguments": arguments})
            response.raise_for_status()
            try:
                data = response.json()
                return data.get("result", data.get("content", data)) if isinstance(data, dict) else data
            except json.JSONDecodeError:
                return response.text

    return Tool(name, description, params, execute, True)


def tavily_tool(api_key: str, api_url: str = "https://api.tavily.com/search") -> Tool:
    async def search(params: dict) -> str:
        if not api_key or api_key == ".":
            raise RuntimeError("Tavily API key is not configured")
        payload = {"api_key": api_key, "query": params["query"], "search_depth": "basic", "max_results": 5}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(api_url, json=payload)
            response.raise_for_status()
            data = response.json()
        if data.get("answer"):
            sources = "\n".join(f"- [{item.get('title', '')}]({item.get('url', '')})" for item in data.get("results", [])[:3])
            return data["answer"] + ("\n\n**来源：**\n" + sources if sources else "")
        return "\n\n".join(f"**{item.get('title', '')}**\n{item.get('content', '')}\n{item.get('url', '')}" for item in data.get("results", [])[:3])

    return Tool("search_web", "搜索互联网获取最新信息", [{"name": "query", "type": "string", "description": "搜索问题", "required": True}], search)


def command_tool(timeout_seconds: int = 30, max_output: int = 65536) -> Tool:
    async def execute(params: dict) -> str:
        command = str(params["command"])
        blocked = ("rm -rf", "format ", "shutdown", "reboot", ":(){")
        if any(value in command.lower() for value in blocked):
            raise ValueError("command rejected by safety policy")
        process = await asyncio.create_subprocess_shell(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout_seconds)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("command timed out") from None
        return output[:max_output].decode(errors="replace")

    return Tool("exec_command", "在受限环境执行命令", [{"name": "command", "type": "string", "description": "命令", "required": True}], execute)
