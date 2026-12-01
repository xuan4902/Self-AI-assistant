from fastapi.testclient import TestClient

from app.core.container import build_services
from app.core.security import AuthError, User
from app.core.settings import AuthSettings, ServerSettings, Settings
from app.main import create_app
from app.services.tool_service import Tool, ToolContext


class MemoryUsers:
    def __init__(self):
        self.users = {}

    def create(self, username, password_hash):
        if username in self.users:
            raise AuthError("user_exists", "用户名已存在")
        user = User(len(self.users) + 1, username, password_hash)
        self.users[username] = user
        return user

    def find_by_username(self, username):
        return self.users.get(username)

    def touch_last_login(self, user_id):
        pass


def api(tmp_path):
    settings = Settings(server=ServerSettings(port=8090), auth=AuthSettings(jwt_secret="s" * 32))
    services = build_services(settings, tmp_path)
    client = TestClient(create_app(settings, MemoryUsers(), services))
    token = client.post("/api/auth/register", json={"username": "alice", "password": "secret-password"}).json()["token"]
    return client, {"Authorization": "Bearer " + token}, services


def test_plan_preview_and_run_observability_routes(tmp_path):
    client, headers, _ = api(tmp_path)
    preview = client.post("/api/plan/preview", headers=headers, json={
        "message": "生成 FastAPI 调研报告", "use_rag": True,
    }).json()
    assert preview["steps"][0]["action"] == "rag_search"
    assert any(step["action"] == "review" for step in preview["steps"])

    response = client.post("/api/chat", headers=headers, json={
        "message": "生成一份 FastAPI 调研报告", "use_rag": True,
    }).json()
    run_id = response["run_id"]
    run = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert run["status"] == "completed"
    steps = client.get(f"/api/runs/{run_id}/steps", headers=headers).json()["items"]
    assert {"research", "writer"} <= {step["node_id"] for step in steps}
    events = client.get(f"/api/runs/{run_id}/events", headers=headers).json()["items"]
    assert events[0]["event_type"] == "plan.created"
    assert client.get("/api/runs", headers=headers).json()["items"]


def test_memory_consolidation_and_projection_status_routes(tmp_path):
    client, headers, _ = api(tmp_path)
    client.post("/api/chat", headers=headers, json={"message": "请记住我喜欢简洁回答"})
    report = client.post("/api/memory/consolidate", headers=headers).json()
    assert {"decayed", "expired", "merged", "scanned"} <= set(report)
    projection = client.get("/api/projection/status", headers=headers).json()
    assert projection["mode"] in {"memory", "postgres"}
    assert client.get("/api/memory/conflicts", headers=headers).status_code == 200
    assert client.post("/api/projection/reconcile", headers=headers).json()["requeued"] >= 0


def test_tool_approval_http_flow_and_audit(tmp_path):
    client, headers, services = api(tmp_path)
    services.tools.register(Tool(
        "write_report", "写报告", [{"name": "title", "type": "string", "required": True}],
        lambda params: "written:" + params["title"], requires_approval=True,
    ))

    pending = client.post("/api/tools/call", headers=headers, json={
        "name": "write_report", "params": {"title": "周报"},
    })
    assert pending.status_code == 202
    approval_id = pending.json()["approval_id"]

    granted = client.post(f"/api/tools/approvals/{approval_id}/grant", headers=headers).json()
    assert granted["ok"] is True
    executed = client.post("/api/tools/call", headers=headers, json={
        "name": "write_report", "params": {"title": "周报"}, "approval_token": approval_id,
    }).json()
    assert executed["tool_result"] == "written:周报"

    audit = client.get("/api/tools/audit", headers=headers).json()["items"]
    assert any(item["status"] == "ok" for item in audit)


def test_metrics_and_readiness_are_public_and_low_cardinality(tmp_path):
    client, headers, _ = api(tmp_path)
    client.get("/api/status", headers=headers)
    metrics = client.get("/metrics").text
    assert "agi_http_requests_total" in metrics
    assert "sk-" not in metrics
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.text == "ok"
