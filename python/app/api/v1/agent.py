"""Agent 辅助接口：计划、运行、记忆治理、工具审批和投影对账。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.core.container import BackendServices
from app.core.dependencies import current_user, parse_body
from app.core.errors import ApprovalRequired, RateLimitExceeded, ToolUnavailable
from app.core.security import TokenIssuer
from app.services.tool_service import ToolContext, mcp_tool


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    """注册计划预览、运行生命周期、记忆治理、工具和状态接口。"""
    user = lambda request: current_user(request, issuer)
    body = parse_body

    @app.get("/api/memory")
    async def memory(request: Request):
        """返回当前用户的完整记忆状态。"""
        user_id, _ = user(request)
        return services.memory.state(user_id)

    @app.get("/api/memory/quarantined")
    async def quarantined(request: Request):
        """列出当前用户被隔离的长期记忆。"""
        user_id, _ = user(request)
        return {"items": services.memory.quarantined(user_id)}

    @app.post("/api/memory/quarantine")
    async def quarantine(request: Request):
        """隔离指定长期记忆。"""
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.quarantine(user_id, memory_id, str(data.get("reason") or "manual")), "id": memory_id}

    @app.post("/api/memory/unquarantine")
    async def unquarantine(request: Request):
        """解除指定长期记忆的隔离状态。"""
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.unquarantine(user_id, memory_id), "id": memory_id}

    @app.get("/api/memory/superseded")
    async def superseded(request: Request):
        """列出已被新内容替代的长期记忆。"""
        user_id, _ = user(request)
        return {"items": services.memory.superseded(user_id)}

    @app.get("/api/memory/conflicts")
    async def conflicts(request: Request):
        """列出当前仍在生效的冲突记忆组。"""
        user_id, _ = user(request)
        return {"items": services.memory.conflicts(user_id)}

    @app.post("/api/memory/resolve")
    async def resolve_conflict(request: Request):
        """人工裁决冲突记忆：保留一条，其余同组记录标记为被替代。"""
        user_id, _ = user(request)
        data = await body(request)
        keep_id = int(data.get("keep_id") or 0)
        if keep_id <= 0:
            return PlainTextResponse("keep_id required", status_code=400)
        drop_ids = [int(value) for value in (data.get("drop_ids") or []) if int(value) > 0]
        result = services.memory.resolve_conflict(user_id, keep_id, drop_ids, str(data.get("reason") or "manual"))
        return JSONResponse(result, status_code=200 if result.get("ok") else 404)

    @app.post("/api/memory/consolidate")
    async def consolidate(request: Request):
        """手动触发记忆衰减、过期淘汰与近似合并。"""
        user_id, _ = user(request)
        return services.memory.consolidate(user_id)

    @app.get("/api/projection/status")
    async def projection_status(request: Request):
        """返回投影 outbox 积压、死信和最老事件延迟。"""
        user(request)
        return services.memory.projection_status()

    @app.post("/api/projection/reconcile")
    async def projection_reconcile(request: Request):
        """把死信事件重新入队，等待投影 worker 重放。"""
        user(request)
        return services.memory.reconcile()

    @app.post("/api/plan/preview")
    async def plan_preview(request: Request):
        """只生成并校验计划，不执行任何工具或检索。"""
        user_id, _ = user(request)
        data = await body(request)
        message = str(data.get("message", "")).strip()
        if not message:
            return PlainTextResponse("message is required", status_code=400)
        try:
            plan = await services.agent.planner.preview(message, bool(data.get("use_rag", False)))
        except ValueError as error:
            return JSONResponse({"error": str(error), "code": "invalid_plan"}, status_code=400)
        return plan

    @app.get("/api/runs")
    async def list_runs(request: Request, limit: int = 20):
        """列出当前用户最近运行，仅返回状态元数据。"""
        user_id, _ = user(request)
        return {"items": services.agent.runs.list_runs(user_id, max(1, min(100, limit)))}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str, request: Request):
        """只向任务所有者返回持久化的运行状态。"""
        user_id, _ = user(request)
        result = services.agent.runs.get(run_id, user_id)
        if result is None:
            return PlainTextResponse("run not found", status_code=404)
        return result

    @app.get("/api/runs/{run_id}/steps")
    async def get_steps(run_id: str, request: Request):
        """返回节点级执行记录，外键查询自动校验所有者。"""
        user_id, _ = user(request)
        if services.agent.runs.get(run_id, user_id) is None:
            return PlainTextResponse("run not found", status_code=404)
        return {"items": services.agent.runs.get_steps(run_id, user_id)}

    @app.get("/api/runs/{run_id}/events")
    async def get_events(run_id: str, request: Request):
        """返回计划、节点和完成事件流。"""
        user_id, _ = user(request)
        if services.agent.runs.get(run_id, user_id) is None:
            return PlainTextResponse("run not found", status_code=404)
        return {"items": services.agent.runs.get_events(run_id, user_id)}

    @app.post("/api/runs/{run_id}/resume")
    async def resume_run(run_id: str, request: Request):
        """从已保存计划恢复执行，已成功节点不会重复产生副作用。"""
        user_id, _ = user(request)
        data = await body(request)
        approval_token = str(data.get("approval_token", ""))
        try:
            response = await services.agent.resume_run(user_id, run_id, approval_token)
        except KeyError:
            return PlainTextResponse("run not found", status_code=404)
        except ValueError as error:
            return PlainTextResponse(str(error), status_code=400)
        return response.to_dict()

    @app.get("/api/tools")
    async def tools(request: Request):
        """返回当前用户可见的工具信息。"""
        user_id, _ = user(request)
        return services.tools.infos(user_id)

    @app.get("/api/tools/audit")
    async def tool_audit(request: Request, limit: int = 50):
        """返回当前用户的脱敏工具调用审计。"""
        user_id, _ = user(request)
        return {"items": services.tools.audit.list(user_id, max(1, min(200, limit)))}

    @app.post("/api/tools/call")
    async def call_tool(request: Request):
        """手动执行工具；敏感工具返回 202 与待审批标识。"""
        user_id, _ = user(request)
        data = await body(request)
        name = str(data.get("name", "")).strip()
        params = data.get("params") or {}
        if not name or not isinstance(params, dict):
            return PlainTextResponse("name and params are required", status_code=400)
        context = ToolContext(
            user_id=user_id, request_id=getattr(request.state, "request_id", ""),
            idempotency_key=str(data.get("idempotency_key", "")),
            approval_token=str(data.get("approval_token", "")),
        )
        try:
            result = await services.tools.call(name, params, context)
        except ApprovalRequired as error:
            return JSONResponse({
                "status": "approval_required", "approval_id": error.approval_id,
                "tool": error.tool_name, "params_digest": error.params_digest,
            }, status_code=202)
        except KeyError as error:
            return PlainTextResponse(str(error), status_code=404)
        except PermissionError as error:
            return PlainTextResponse(str(error), status_code=403)
        except RateLimitExceeded as error:
            return PlainTextResponse(str(error), status_code=429)
        except ToolUnavailable as error:
            return PlainTextResponse(str(error), status_code=503)
        except ValueError as error:
            return PlainTextResponse(str(error), status_code=400)
        return result

    @app.get("/api/tools/approvals/{approval_id}")
    async def get_approval(approval_id: str, request: Request):
        """读取审批单状态，只有所有者可见。"""
        user_id, _ = user(request)
        record = services.tools.audit.get_approval(approval_id)
        if record is None or record["user_id"] != user_id:
            return PlainTextResponse("approval not found", status_code=404)
        return record

    @app.post("/api/tools/approvals/{approval_id}/grant")
    async def grant_approval(approval_id: str, request: Request):
        """批准一次敏感工具调用，返回的标识可作为恢复时的 approval_token。"""
        user_id, _ = user(request)
        record = services.tools.audit.decide(approval_id, user_id, True)
        if record is None:
            return PlainTextResponse("approval not found or already decided", status_code=404)
        return {"ok": True, "approval_token": approval_id, "approval": record}

    @app.post("/api/tools/approvals/{approval_id}/deny")
    async def deny_approval(approval_id: str, request: Request):
        """拒绝一次敏感工具调用。"""
        user_id, _ = user(request)
        record = services.tools.audit.decide(approval_id, user_id, False)
        if record is None:
            return PlainTextResponse("approval not found or already decided", status_code=404)
        return {"ok": True, "approval": record}

    @app.post("/api/tools/mcp")
    async def register_mcp(request: Request):
        """注册一个远程 MCP 工具，默认归属当前用户。"""
        user_id, _ = user(request)
        data = await body(request)
        if not data.get("name") or not data.get("endpoint"):
            return PlainTextResponse("name and endpoint are required", status_code=400)
        try:
            policy = getattr(services.settings, "tools", {})
            allowed_hosts = policy.get("remote_allowed_hosts", []) if isinstance(policy, dict) else []
            tool = mcp_tool(str(data["name"]), str(data.get("description", "")), str(data["endpoint"]),
                            data.get("params") or [], allowed_hosts)
        except ValueError as error:
            return PlainTextResponse(str(error), status_code=400)
        services.tools.register(tool, owner=user_id)
        return {"ok": True, "name": tool.name}

    @app.get("/api/skills/marketplace")
    async def marketplace(request: Request):
        """返回可安装的 Skill 清单。"""
        user(request)
        return services.skills.marketplace()

    @app.get("/api/skills/installed")
    async def installed(request: Request):
        """返回当前用户已安装的 Skill。"""
        user_id, _ = user(request)
        return {"skills": services.skills.installed(user_id)}

    @app.post("/api/skills/install")
    async def install(request: Request):
        """为当前用户安装指定 Skill。"""
        user_id, _ = user(request)
        data = await body(request)
        skill_id = str(data.get("skill_id", ""))
        if not skill_id:
            return PlainTextResponse("skill_id is required", status_code=400)
        try:
            services.skills.install(user_id, skill_id)
        except KeyError:
            return PlainTextResponse("广场中找不到该 skill", status_code=404)
        return {"ok": True, "skill_id": skill_id}

    @app.post("/api/skills/uninstall")
    async def uninstall(request: Request):
        """卸载当前用户的指定 Skill。"""
        user_id, _ = user(request)
        data = await body(request)
        skill_id = str(data.get("skill_id", ""))
        return {"ok": services.skills.uninstall(user_id, skill_id), "skill_id": skill_id}

    @app.post("/api/skills/toggle")
    async def toggle(request: Request):
        """启用或停用已安装的 Skill。"""
        user_id, _ = user(request)
        data = await body(request)
        skill_id, enabled = str(data.get("skill_id", "")), bool(data.get("enabled", False))
        return {"ok": services.skills.toggle(user_id, skill_id, enabled), "skill_id": skill_id, "enabled": enabled}

    @app.get("/api/snapshots")
    async def snapshots(request: Request):
        """返回 Agent 运行快照摘要。"""
        user(request)
        return [{"index": index, "timestamp": snap["timestamp"], "steps": len(snap["state"]["steps"])}
                for index, snap in enumerate(services.agent.snapshots)]

    @app.get("/api/status")
    async def status(request: Request):
        """汇总当前用户和基础设施的运行状态。"""
        user_id, _ = user(request)
        return services.status(user_id)
