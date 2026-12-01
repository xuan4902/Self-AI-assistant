import json

from fastapi.testclient import TestClient

from app.main import create_app
from app.core.security import AuthError, User
from app.core.settings import AuthSettings, ServerSettings, Settings
from app.core.container import build_services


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
    settings = Settings(
        server=ServerSettings(port=8090),
        auth=AuthSettings(jwt_secret="s" * 32),
    )
    services = build_services(settings, tmp_path)
    client = TestClient(create_app(settings, MemoryUsers(), services))
    token = client.post("/api/auth/register", json={"username": "alice", "password": "secret-password"}).json()["token"]
    return client, {"Authorization": "Bearer " + token}


def test_document_rag_and_status_routes(tmp_path):
    client, headers = api(tmp_path)
    upload = client.post("/api/upload", headers=headers, json={"content": "FastAPI 提供 Python HTTP 服务。"})
    assert upload.status_code == 200
    assert upload.json()["chunk_count"] > 0

    created = client.post("/api/documents", headers=headers, json={
        "title": "迁移说明", "content_md": "Python 后端迁移内容", "ingest_to_rag": True,
    })
    assert created.status_code == 200
    document_id = created.json()["document"]["id"]
    assert client.get("/api/documents", headers=headers).json()["documents"]
    assert client.get(f"/api/documents/{document_id}", headers=headers).status_code == 200
    assert client.post(f"/api/documents/{document_id}/ingest", headers=headers, json={}).status_code == 200

    status = client.get("/api/status", headers=headers).json()
    assert status["rag"]["loaded"] is True
    assert "infrastructure" in status

    deleted = client.post("/api/docs/delete", headers=headers, json={"doc_hash": upload.json()["doc_hash"]})
    assert deleted.json()["ok"] is True


def test_chat_memory_snapshot_and_sse_routes(tmp_path):
    client, headers = api(tmp_path)
    response = client.post("/api/chat", headers=headers, json={"message": "请记住我喜欢简洁回答", "use_rag": False})
    assert response.status_code == 200
    assert response.json()["mode"] == "react"

    memory = client.get("/api/memory", headers=headers).json()
    assert memory["short_term"]
    assert memory["preference"]
    memory_id = memory["long_term"][0]["id"]
    assert client.post("/api/memory/quarantine", headers=headers, json={"id": memory_id}).json()["ok"] is True
    assert client.get("/api/memory/quarantined", headers=headers).json()["items"]
    assert client.post("/api/memory/unquarantine", headers=headers, json={"id": memory_id}).json()["ok"] is True
    assert client.get("/api/snapshots", headers=headers).json()

    with client.stream("POST", "/api/chat/stream", headers=headers, json={"message": "你好", "use_rag": False}) as stream:
        body = "".join(stream.iter_text())
    assert "event: start" in body
    assert "event: route" in body
    assert "event: token" in body
    assert "event: done" in body
    assert client.post("/api/chat/cancel", headers=headers).json()["ok"] is True


def test_tools_and_skills_routes(tmp_path):
    client, headers = api(tmp_path)
    assert isinstance(client.get("/api/tools", headers=headers).json(), list)
    registered = client.post("/api/tools/mcp", headers=headers, json={
        "name": "remote_echo", "description": "远程回显",
        "endpoint": "https://example.com/tool", "params": [],
    })
    assert registered.json() == {"ok": True, "name": "remote_echo"}

    market = client.get("/api/skills/marketplace", headers=headers).json()
    skill_id = market["featured"][0]["id"]
    assert client.post("/api/skills/install", headers=headers, json={"skill_id": skill_id}).json()["ok"] is True
    assert client.post("/api/skills/toggle", headers=headers, json={"skill_id": skill_id, "enabled": True}).json()["ok"] is True
    assert client.get("/api/skills/installed", headers=headers).json()["skills"][0]["enabled"] is True
    assert client.post("/api/skills/uninstall", headers=headers, json={"skill_id": skill_id}).json()["ok"] is True


def test_all_business_routes_require_auth(tmp_path):
    settings = Settings(server=ServerSettings(port=8090), auth=AuthSettings(jwt_secret="s" * 32))
    client = TestClient(create_app(settings, MemoryUsers(), build_services(settings, tmp_path)))
    for method, path in [("get", "/api/status"), ("get", "/api/tools"), ("get", "/api/documents")]:
        response = getattr(client, method)(path)
        assert response.status_code == 401
        assert response.json()["code"] == "missing_token"


def test_documents_are_not_visible_to_other_users(tmp_path):
    client, alice_headers = api(tmp_path)
    bob = client.post("/api/auth/register", json={"username": "bob", "password": "secret-password"}).json()
    bob_headers = {"Authorization": "Bearer " + bob["token"]}
    created = client.post("/api/documents", headers=alice_headers, json={
        "title": "私有文档", "content_md": "内部 FastAPI 方案", "ingest_to_rag": True,
    }).json()
    document_id = created["document"]["id"]

    assert client.get("/api/documents", headers=bob_headers).json()["documents"] == []
    assert client.get(f"/api/documents/{document_id}", headers=bob_headers).status_code == 404
    assert client.post("/api/chat", headers=bob_headers, json={"message": "FastAPI 方案", "use_rag": True}).json()["search_results"] == []
    assert client.get("/api/status", headers=bob_headers).json()["rag_chunks"] == []
    bob_upload = client.post("/api/upload", headers=bob_headers, json={"content": "乙方专属文档"}).json()
    assert all("内部 FastAPI 方案" not in chunk["content"] for chunk in bob_upload["chunks"])

    bob_document = client.post("/api/documents", headers=bob_headers, json={
        "title": "乙方文档", "content_md": "乙方内容",
    }).json()["document"]["id"]
    foreign_version = created["version"]["id"]
    assert client.post(f"/api/documents/{bob_document}/ingest", headers=bob_headers,
                       json={"version_id": foreign_version}).status_code == 400
