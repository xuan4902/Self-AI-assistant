"""工具服务：统一注册、策略、参数校验、审批、审计与受控调用。"""

from __future__ import annotations

import asyncio
import http.client
import inspect
import ipaddress
import json
import logging
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from app.core.errors import ApprovalRequired, RateLimitExceeded, ToolUnavailable
from app.core.metrics import METRICS
from app.core.rate_limit import SlidingWindowLimiter
from app.core.tracing import log_event, span
from app.services.tool_audit import ToolAuditStore, digest_of

logger = logging.getLogger(__name__)


@dataclass
class Tool:
    """描述工具元数据及其执行函数。"""
    name: str
    description: str
    parameters: list[dict] = field(default_factory=list)
    execute: Callable[[dict], Any] | None = None
    is_mcp: bool = False
    retryable: bool = False
    owner: str = "global"
    requires_approval: bool = False
    max_concurrency: int = 4
    rate_limit_per_minute: int = 0

    def info(self) -> dict:
        """返回可公开给接口的工具信息。"""
        result: dict[str, Any] = {"name": self.name, "description": self.description}
        if self.is_mcp:
            result["is_mcp"] = True
        if self.parameters:
            result["params"] = self.parameters
        if self.owner != "global":
            result["owner"] = self.owner
        if self.requires_approval:
            result["requires_approval"] = True
        return result


@dataclass
class ToolContext:
    """一次工具调用的用户、运行和审批上下文。"""
    user_id: str = ""
    run_id: str = ""
    request_id: str = ""
    approval_token: str = ""
    idempotency_key: str = ""


class ToolPolicy:
    """按 allow/deny/approval 三类清单决定工具是否可执行。"""

    def __init__(self, allow: list[str] | None = None, deny: list[str] | None = None,
                 approval: list[str] | None = None) -> None:
        """保存工具名清单；allow 为空表示不限制。"""
        self.allow = {str(value) for value in (allow or [])}
        self.deny = {str(value) for value in (deny or [])}
        self.approval = {str(value) for value in (approval or [])}

    def decide(self, tool: Tool) -> str:
        """返回 allow、deny 或 approval。"""
        if tool.name in self.deny:
            return "deny"
        if tool.requires_approval or tool.name in self.approval:
            return "approval"
        if self.allow and tool.name not in self.allow:
            return "deny"
        return "allow"


class ToolRegistry:
    """保存工具并统一执行策略、并发、超时和审计。"""

    def __init__(self, timeout_seconds: float = 10.0, policy: ToolPolicy | None = None,
                 audit: ToolAuditStore | None = None, failure_threshold: int = 5,
                 cooldown_seconds: float = 30.0) -> None:
        """创建空工具注册表并设置执行与熔断参数。"""
        if timeout_seconds <= 0:
            raise ValueError("tool timeout must be positive")
        self.timeout_seconds = timeout_seconds
        self.policy = policy or ToolPolicy()
        self.audit = audit or ToolAuditStore()
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(1.0, cooldown_seconds)
        self._tools: dict[str, Tool] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._limiters: dict[str, SlidingWindowLimiter] = {}

    def register(self, tool: Tool, owner: str | None = None) -> None:
        """按名称注册或替换工具；可按用户归属隔离。"""
        if not tool.name.strip():
            raise ValueError("tool name is required")
        if owner:
            tool.owner = str(owner)
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        """按名称查找工具。"""
        return self._tools.get(name)

    def all(self, user_id: str | None = None) -> dict[str, Tool]:
        """返回工具映射副本；指定用户时只包含全局和该用户工具。"""
        if user_id is None:
            return dict(self._tools)
        return {name: tool for name, tool in self._tools.items() if tool.owner in ("global", str(user_id))}

    def infos(self, user_id: str | None = None) -> list[dict]:
        """按名称排序返回当前用户可见的工具信息。"""
        tools = self.all(user_id)
        return [tools[name].info() for name in sorted(tools)]

    async def call(self, name: str, params: dict, context: ToolContext | None = None) -> dict:
        """校验参数、策略和审批后执行工具，并记录可追溯审计。"""
        context = context or ToolContext()
        tool = self._visible_tool(name, context.user_id)
        if not isinstance(params, dict):
            raise ValueError("tool parameters must be an object")
        _validate_params(tool, params)
        decision = self.policy.decide(tool)
        params_digest = digest_of(params)
        if decision == "deny":
            self._audit(context, tool, "denied", params_digest=params_digest, error_class="policy_denied")
            raise PermissionError(f"tool is disabled by policy: {name}")
        if decision == "approval":
            self._require_approval(tool, context, params_digest)
        self._check_breaker(tool.name)
        self._check_rate(context.user_id, tool)

        replay = self.audit.get_idempotent(context.idempotency_key, context.user_id)
        if replay is not None:
            METRICS.inc("agi_tool_calls_total", tool=tool.name, status="replayed")
            return {**replay, "replayed": True}

        semaphore = self._semaphores.setdefault(tool.name, asyncio.Semaphore(max(1, tool.max_concurrency)))
        started = time.perf_counter()
        status, error_class = "ok", ""
        try:
            async with semaphore:
                result = await self._invoke(tool, params)
            value = {"tool_name": name, "params": params, "tool_result": result}
            self._consecutive_failures[tool.name] = 0
            self._opened_at.pop(tool.name, None)
            self.audit.save_idempotent(context.idempotency_key, context.user_id, name, value)
            return value
        except TimeoutError:
            status, error_class = "timeout", "timeout"
            self._trip(tool.name)
            raise
        except (PermissionError, RateLimitExceeded, ToolUnavailable):
            status, error_class = "denied", "policy_denied"
            raise
        except Exception as error:
            status, error_class = "error", type(error).__name__
            self._trip(tool.name)
            raise
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 3)
            self._audit(context, tool, status, params_digest=params_digest,
                        error_class=error_class, duration_ms=duration_ms,
                        idempotency_key=context.idempotency_key)
            METRICS.inc("agi_tool_calls_total", tool=tool.name, status=status)
            METRICS.observe("agi_tool_duration_ms", duration_ms, tool=tool.name)
            log_event("tool_call", tool=tool.name, status=status, duration_ms=duration_ms,
                      error_class=error_class or None)

    async def _invoke(self, tool: Tool, params: dict) -> Any:
        """在可取消任务中执行异步工具或线程中的同步工具。"""
        async def invoke():
            if inspect.iscoroutinefunction(tool.execute):
                value = await tool.execute(params)
            else:
                value = await asyncio.to_thread(tool.execute, params)
            return await value if inspect.isawaitable(value) else value

        with span("tool.invoke", tool=tool.name):
            result = await asyncio.wait_for(invoke(), timeout=self.timeout_seconds)
        return str(result)

    def _visible_tool(self, name: str, user_id: str) -> Tool:
        """检查工具是否存在以及当前用户是否有权使用。"""
        tool = self.get(name)
        if tool is None or tool.execute is None:
            raise KeyError(f"tool not found: {name}")
        if user_id and tool.owner not in ("global", str(user_id)):
            raise PermissionError(f"tool does not belong to user: {name}")
        return tool

    def _require_approval(self, tool: Tool, context: ToolContext, params_digest: str) -> None:
        """没有有效审批令牌时创建审批单并中断执行。"""
        if not context.approval_token:
            approval_id = self.audit.request_approval(context.user_id, tool.name, params_digest, context.run_id)
            self._audit(context, tool, "approval_required", params_digest=params_digest,
                        error_class="approval_required", approval_id=approval_id)
            raise ApprovalRequired(approval_id, tool.name, params_digest)
        record = self.audit.get_approval(context.approval_token)
        if record is None or record["user_id"] != str(context.user_id) or record["status"] != "approved" \
                or record["tool_name"] != tool.name or record.get("params_digest") != params_digest:
            raise PermissionError("approval token is invalid for this call")

    def _check_rate(self, user_id: str, tool: Tool) -> None:
        """按用户和工具执行每分钟调用上限。"""
        if tool.rate_limit_per_minute <= 0:
            return
        limiter = self._limiters.setdefault(tool.name, SlidingWindowLimiter(tool.rate_limit_per_minute, 60))
        allowed, retry_after = limiter.allow(str(user_id) or "anonymous")
        if not allowed:
            METRICS.inc("agi_tool_rate_limited_total", tool=tool.name)
            raise RateLimitExceeded(f"tool rate limit exceeded, retry after {retry_after}s")

    def _check_breaker(self, name: str) -> None:
        """熔断打开期间直接失败，冷却结束后允许半开重试。"""
        opened = self._opened_at.get(name)
        if opened is not None and time.monotonic() - opened < self.cooldown_seconds:
            raise ToolUnavailable(f"tool circuit is open: {name}")

    def _trip(self, name: str) -> None:
        """累计连续失败，达到阈值时打开熔断。"""
        failures = self._consecutive_failures.get(name, 0) + 1
        self._consecutive_failures[name] = failures
        if failures >= self.failure_threshold:
            self._opened_at[name] = time.monotonic()
            METRICS.inc("agi_tool_circuit_open_total", tool=name)

    def _audit(self, context: ToolContext, tool: Tool, status: str, **kwargs) -> None:
        """统一审计入口；审计失败不阻断业务调用。"""
        try:
            self.audit.record(user_id=context.user_id, tool_name=tool.name, status=status,
                              request_id=context.request_id, run_id=context.run_id, **kwargs)
        except Exception:
            logger.exception("工具审计写入失败：%s", tool.name)


def _validate_params(tool: Tool, params: dict) -> None:
    """校验未知参数、类型及常见的长度、范围、枚举约束。"""
    declared = {item["name"]: item for item in tool.parameters}
    for key in params.keys() - declared.keys():
        raise ValueError(f"unexpected parameter: {key}")
    checks = {
        "string": lambda value: isinstance(value, str),
        "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
        "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
        "boolean": lambda value: isinstance(value, bool),
        "object": lambda value: isinstance(value, dict),
        "array": lambda value: isinstance(value, list),
    }
    for parameter in tool.parameters:
        key = parameter["name"]
        if key not in params:
            if parameter.get("required"):
                raise ValueError(f"missing required parameter: {key}")
            continue
        expected = parameter.get("type", "string")
        value = params[key]
        if expected not in checks or not checks[expected](value):
            raise ValueError(f"invalid parameter type: {key} must be {expected}")
        if "enum" in parameter and value not in parameter["enum"]:
            raise ValueError(f"parameter {key} is not in enum")
        if isinstance(value, str):
            if "min_length" in parameter and len(value) < int(parameter["min_length"]):
                raise ValueError(f"parameter {key} is too short")
            if "max_length" in parameter and len(value) > int(parameter["max_length"]):
                raise ValueError(f"parameter {key} is too long")
            if "pattern" in parameter and not __import__("re").fullmatch(str(parameter["pattern"]), value):
                raise ValueError(f"parameter {key} does not match pattern")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in parameter and value < parameter["minimum"]:
                raise ValueError(f"parameter {key} is below minimum")
            if "maximum" in parameter and value > parameter["maximum"]:
                raise ValueError(f"parameter {key} is above maximum")
        if isinstance(value, list) and "max_items" in parameter and len(value) > int(parameter["max_items"]):
            raise ValueError(f"parameter {key} exceeds max_items")


def mcp_tool(name: str, description: str, endpoint: str, params: list[dict], allowed_hosts: list[str] | None = None) -> Tool:
    """创建受主机白名单约束的远程 HTTP 工具。"""
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("MCP endpoint must be an absolute HTTP(S) URL")
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost") or _private_address(hostname):
        raise ValueError("private or local MCP endpoint is forbidden")
    allowed = {host.lower().rstrip(".") for host in (allowed_hosts or [])}

    async def execute(arguments: dict) -> str:
        """验证目标解析结果后发送远程工具参数。"""
        if hostname not in allowed:
            raise PermissionError("remote tool host is not in allowlist")
        addresses = await asyncio.to_thread(socket.getaddrinfo, hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        if not addresses or any(_private_address(str(row[4][0])) for row in addresses):
            raise PermissionError("remote tool resolved to private address")
        address = str(addresses[0][4][0])
        return await asyncio.to_thread(_post_pinned, parsed, address, {"name": name, "arguments": arguments})

    return Tool(name, description, params, execute, True)


def _private_address(host: str) -> bool:
    """判断 IP 字面量是否不能作为远程工具目标。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not address.is_global


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """把 HTTP 连接固定到已验证的 IP，同时保留原始 Host。"""
    source_address: tuple[str, int] | None

    def __init__(self, host: str, port: int, address: str, timeout: float = 10) -> None:
        """保存目标域名和连接用的固定地址。"""
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self) -> None:
        """直接连接固定 IP，避免请求阶段再次解析域名。"""
        self.sock = socket.create_connection((self.address, self.port), timeout=self.timeout, source_address=self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """把 TLS 连接固定到已验证的 IP，同时按域名校验证书。"""
    source_address: tuple[str, int] | None
    _context: ssl.SSLContext

    def __init__(self, host: str, port: int, address: str, timeout: float = 10) -> None:
        """保存证书校验域名和连接用的固定地址。"""
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self) -> None:
        """用固定 IP 建立连接，并以原始域名完成 TLS 握手。"""
        raw = socket.create_connection((self.address, self.port), timeout=self.timeout, source_address=self.source_address)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _post_pinned(parsed, address: str, payload: dict) -> str:
    """向已校验地址发送有限大小的 JSON 请求，不跟随重定向。"""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    connection_type = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
    connection = connection_type(parsed.hostname, port, address)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    try:
        connection.request("POST", path, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(1_000_001)
        if len(raw) > 1_000_000:
            raise ValueError("remote tool response is too large")
        if response.status >= 400:
            raise RuntimeError(f"remote tool returned HTTP {response.status}")
        text = raw.decode("utf-8", errors="replace")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return text
        value = data.get("result", data.get("content", data)) if isinstance(data, dict) else data
        return str(value)
    finally:
        connection.close()


def tavily_tool(api_key: str, api_url: str = "https://api.tavily.com/search") -> Tool:
    """创建网络搜索工具：优先 Tavily，未配置 key 时回退 Bing 网页/RSS。"""

    async def bing_fallback(query: str) -> str:
        """免密钥兜底：先解析网页结果（更贴近搜索词），失败再用 RSS。"""
        import html as html_lib
        import re
        import xml.etree.ElementTree as ET

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        async with httpx.AsyncClient(timeout=20, headers=headers, follow_redirects=True) as client:
            page = await client.get("https://cn.bing.com/search", params={"q": query})
            page.raise_for_status()
        matches = re.findall(
            r'<li class="b_algo".*?<h2[^>]*><a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page.text, re.S,
        )[:5]
        if matches:
            lines = []
            for link, raw_title in matches:
                title = html_lib.unescape(re.sub("<[^>]+>", "", raw_title)).strip()
                lines.append(f"**{title}**\n{link}")
            return "\n\n".join(lines) + "\n\n（来源：Bing 网页搜索，未配置 Tavily key 时的兜底结果）"

        async with httpx.AsyncClient(timeout=20, headers=headers, follow_redirects=True) as client:
            response = await client.get("https://cn.bing.com/search", params={"q": query, "format": "rss"})
            response.raise_for_status()
        try:
            items = ET.fromstring(response.text).findall(".//item")[:5]
        except ET.ParseError:
            items = []
        if not items:
            return "搜索未返回结果；可在 https://tavily.com 申请 TAVILY_API_KEY 获得更稳定的联网搜索。"
        lines = []
        for item in items:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            description = (item.findtext("description") or "").strip()
            lines.append(f"**{title}**\n{description}\n{link}")
        return "\n\n".join(lines) + "\n\n（来源：Bing RSS）"

    async def search(params: dict) -> str:
        """执行搜索并整理答案和来源。"""
        query = str(params.get("query") or "").strip()
        if not query:
            raise RuntimeError("query is required")
        if not api_key or api_key == ".":
            return await bing_fallback(query)
        payload = {"api_key": api_key, "query": query, "search_depth": "basic", "max_results": 5}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(api_url, json=payload)
            response.raise_for_status()
            data = response.json()
        if data.get("answer"):
            sources = "\n".join(f"- [{item.get('title', '')}]({item.get('url', '')})" for item in data.get("results", [])[:3])
            return data["answer"] + ("\n\n**来源：**\n" + sources if sources else "")
        return "\n\n".join(f"**{item.get('title', '')}**\n{item.get('content', '')}\n{item.get('url', '')}" for item in data.get("results", [])[:3])

    return Tool("search_web", "搜索互联网获取最新信息", [{"name": "query", "type": "string", "description": "搜索问题", "required": True, "max_length": 500}], search, retryable=True)
