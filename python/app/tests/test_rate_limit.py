from app.core.rate_limit import SlidingWindowLimiter
from fastapi.testclient import TestClient

from app.core.container import build_services
from app.core.settings import AuthSettings, Settings
from app.main import create_app


def test_rate_limit_blocks_excess_request_and_recovers_after_window():
    current = [100.0]
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60, clock=lambda: current[0])

    assert limiter.allow("alice") == (True, 0)
    assert limiter.allow("alice") == (True, 0)
    assert limiter.allow("alice") == (False, 60)
    assert limiter.allow("bob") == (True, 0)
    current[0] = 161.0
    assert limiter.allow("alice") == (True, 0)


def test_chat_route_returns_429_with_retry_header(tmp_path):
    settings = Settings(auth=AuthSettings(jwt_secret="s" * 32), rate_limit={"limit": 1, "window_seconds": 60})
    app = create_app(settings, users=object(), services=build_services(settings, tmp_path))
    client = TestClient(app)

    assert client.post("/api/chat", json={"message": "你好"}).status_code == 401
    blocked = client.post("/api/chat", json={"message": "你好"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    assert blocked.headers["X-Request-ID"]


def test_invalid_bearer_values_cannot_bypass_ip_limit(tmp_path):
    settings = Settings(auth=AuthSettings(jwt_secret="s" * 32), rate_limit={"limit": 1, "window_seconds": 60})
    client = TestClient(create_app(settings, users=object(), services=build_services(settings, tmp_path)))

    assert client.post("/api/chat", headers={"Authorization": "Bearer invalid-one"}, json={"message": "你好"}).status_code == 401
    assert client.post("/api/chat", headers={"Authorization": "Bearer invalid-two"}, json={"message": "你好"}).status_code == 429


def test_rate_limiter_reclaims_expired_callers():
    current = [0.0]
    limiter = SlidingWindowLimiter(limit=1, window_seconds=5, clock=lambda: current[0])
    assert limiter.allow("old") == (True, 0)
    current[0] = 6.0
    assert limiter.allow("new") == (True, 0)
    assert "old" not in limiter._calls
