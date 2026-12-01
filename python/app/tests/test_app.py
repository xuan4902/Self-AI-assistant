from datetime import datetime, timedelta, timezone

import jwt
import psycopg
from fastapi.testclient import TestClient

from app.core.security import AuthError, User
from app.core.settings import AuthSettings, ServerSettings, Settings
from app.main import create_app


class MemoryUsers:
    def __init__(self):
        self.users = {}

    def create(self, username, password_hash):
        if username in self.users:
            raise AuthError("user_exists", "用户名已存在")
        user = User(id=len(self.users) + 1, username=username, password_hash=password_hash)
        self.users[username] = user
        return user

    def find_by_username(self, username):
        return self.users.get(username)

    def touch_last_login(self, user_id):
        pass


def client():
    settings = Settings(
        server=ServerSettings(port=8090),
        auth=AuthSettings(jwt_secret="s" * 32, jwt_issuer="agi-assistant", jwt_ttl_hours=168),
    )
    return TestClient(create_app(settings, MemoryUsers()))


def test_health_endpoints_are_public():
    api = client()

    assert api.get("/healthz").status_code == 200
    assert api.get("/healthz").text == "ok"
    assert api.get("/readyz").status_code == 200
    assert api.get("/readyz").text == "ok"


def test_register_login_and_me_keep_go_response_fields():
    api = client()
    registered = api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"})
    assert registered.status_code == 200
    body = registered.json()
    assert set(body) == {"token", "expires_at", "refresh_token", "refresh_expires_at", "user_id", "username"}
    assert body["user_id"] == 1
    assert body["username"] == "alice"

    me = api.get("/api/auth/me", headers={"Authorization": "Bearer " + body["token"]})
    assert me.status_code == 200
    assert me.json() == {"user_id": "1", "username": "alice"}

    login = api.post("/api/auth/login", json={"username": "alice", "password": "secret-password"})
    assert login.status_code == 200
    assert login.json()["user_id"] == 1


def test_refresh_rotates_and_revoke_invalidates_session():
    api = client()
    first = api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"}).json()
    refreshed = api.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert refreshed.status_code == 200
    second = refreshed.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert api.get("/api/auth/me", headers={"Authorization": "Bearer " + second["token"]}).status_code == 200

    assert api.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401
    assert api.post("/api/auth/revoke", json={"refresh_token": second["refresh_token"]}).json()["revoked"] is True
    assert api.post("/api/auth/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 401


def test_login_rate_limit_returns_429():
    settings = Settings(server=ServerSettings(port=8090),
                        auth=AuthSettings(jwt_secret="s" * 32, login_limit=2, login_window_seconds=60))
    api = TestClient(create_app(settings, MemoryUsers()))
    assert api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"}).status_code == 200
    assert api.post("/api/auth/login", json={"username": "alice", "password": "secret-password"}).status_code == 200
    limited = api.post("/api/auth/login", json={"username": "alice", "password": "secret-password"})
    assert limited.status_code == 429
    assert limited.json()["code"] == "rate_limited"


def test_auth_errors_have_go_codes_and_request_id():
    api = client()
    invalid = api.post("/api/auth/register", json={"username": "ab", "password": "secret-password"})
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_input"
    assert invalid.json()["request_id"]

    api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"})
    duplicate = api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"})
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "user_exists"

    bad_login = api.post("/api/auth/login", json={"username": "alice", "password": "wrong-password"})
    assert bad_login.status_code == 401
    assert bad_login.json()["code"] == "invalid_credentials"

    for header, code in [(None, "missing_token"), ("Bearer garbage", "invalid_token")]:
        headers = {} if header is None else {"Authorization": header}
        response = api.get("/api/auth/me", headers=headers)
        assert response.status_code == 401
        assert response.json()["code"] == code
        assert response.json()["request_id"]


def test_invalid_json_and_expired_token_match_go_errors():
    api = client()
    invalid = api.post(
        "/api/auth/register",
        content="{broken",
        headers={"content-type": "application/json"},
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_body"

    expired = jwt.encode(
        {"sub": "1", "username": "alice", "iss": "agi-assistant",
         "exp": datetime.now(timezone.utc) - timedelta(seconds=1)},
        "s" * 32,
        algorithm="HS256",
    )
    response = api.get("/api/auth/me", headers={"Authorization": "Bearer " + expired})
    assert response.status_code == 401
    assert response.json()["code"] == "token_expired"


def test_missing_credential_field_matches_go_zero_value_validation():
    response = client().post("/api/auth/register", json={"username": "alice"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_input"


def test_non_object_auth_body_is_rejected_as_invalid_body():
    response = client().post("/api/auth/register", json=["alice", "secret-password"])

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_body"


def test_database_unavailable_returns_internal_error_with_request_id():
    class DownUsers(MemoryUsers):
        def create(self, username, password_hash):
            raise psycopg.OperationalError("database unavailable")

    settings = Settings(
        server=ServerSettings(port=8090),
        auth=AuthSettings(jwt_secret="s" * 32),
    )
    api = TestClient(create_app(settings, DownUsers()))
    response = api.post("/api/auth/register", json={"username": "alice", "password": "secret-password"})
    assert response.status_code == 500
    assert response.json()["code"] == "internal"
    assert response.json()["request_id"]
