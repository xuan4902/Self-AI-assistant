"""Version 1 HTTP routes."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from app.core.dependencies import current_user, parse_body
from app.core.security import TokenIssuer
from app.core.container import BackendServices
from app.services.tool_service import mcp_tool


def register_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    user = lambda request: current_user(request, issuer)
    body = parse_body

    @app.get("/api/memory")
    async def memory(request: Request):
        user_id, _ = user(request)
        return services.memory.state(user_id)

    @app.get("/api/memory/quarantined")
    async def quarantined(request: Request):
        user_id, _ = user(request)
        return {"items": services.memory.quarantined(user_id)}

    @app.post("/api/memory/quarantine")
    async def quarantine(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.quarantine(user_id, memory_id, str(data.get("reason") or "manual")), "id": memory_id}

    @app.post("/api/memory/unquarantine")
    async def unquarantine(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        memory_id = int(data.get("id", 0))
        if memory_id <= 0:
            return PlainTextResponse("id required", status_code=400)
        return {"ok": services.memory.unquarantine(user_id, memory_id), "id": memory_id}

    @app.get("/api/memory/superseded")
    async def superseded(request: Request):
        user_id, _ = user(request)
        return {"items": services.memory.superseded(user_id)}

    @app.get("/api/tools")
    async def tools(request: Request):
        user(request)
        return services.tools.infos()

    @app.post("/api/tools/mcp")
    async def register_mcp(request: Request):
        user(request)
        data = await body(request)
        if not data.get("name") or not data.get("endpoint"):
            return PlainTextResponse("name and endpoint are required", status_code=400)
        try:
            tool = mcp_tool(str(data["name"]), str(data.get("description", "")), str(data["endpoint"]), data.get("params") or [])
        except ValueError as error:
            return PlainTextResponse(str(error), status_code=400)
        services.tools.register(tool)
        return {"ok": True, "name": tool.name}

    @app.get("/api/skills/marketplace")
    async def marketplace(request: Request):
        user(request)
        return services.skills.marketplace()

    @app.get("/api/skills/installed")
    async def installed(request: Request):
        user_id, _ = user(request)
        return {"skills": services.skills.installed(user_id)}

    @app.post("/api/skills/install")
    async def install(request: Request):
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
        user_id, _ = user(request)
        data = await body(request)
        skill_id = str(data.get("skill_id", ""))
        return {"ok": services.skills.uninstall(user_id, skill_id), "skill_id": skill_id}

    @app.post("/api/skills/toggle")
    async def toggle(request: Request):
        user_id, _ = user(request)
        data = await body(request)
        skill_id, enabled = str(data.get("skill_id", "")), bool(data.get("enabled", False))
        return {"ok": services.skills.toggle(user_id, skill_id, enabled), "skill_id": skill_id, "enabled": enabled}

    @app.get("/api/snapshots")
    async def snapshots(request: Request):
        user(request)
        return [{"index": index, "timestamp": snap["timestamp"], "steps": len(snap["state"]["steps"])} for index, snap in enumerate(services.agent.snapshots)]

    @app.get("/api/status")
    async def status(request: Request):
        user_id, _ = user(request)
        return services.status(user_id)
