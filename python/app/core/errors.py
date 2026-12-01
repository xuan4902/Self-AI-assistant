"""跨模块共享的领域异常，避免服务层互相导入造成循环依赖。"""

from __future__ import annotations


class ApprovalRequired(Exception):
    """敏感工具有副作用且尚未获得用户授权。"""

    def __init__(self, approval_id: str, tool_name: str, params_digest: str = "") -> None:
        """保存审批标识和被拦截的工具信息。"""
        self.approval_id = approval_id
        self.tool_name = tool_name
        self.params_digest = params_digest
        super().__init__(f"tool {tool_name} requires approval: {approval_id}")


class ToolUnavailable(Exception):
    """工具被策略禁用、熔断或并发额满。"""


class RateLimitExceeded(Exception):
    """调用者或工具级限流命中。"""
