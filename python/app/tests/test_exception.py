from fastapi.testclient import TestClient

from app.core.settings import AuthSettings, Settings
from app.main import create_app


def test_unexpected_error_has_global_json_envelope():
    settings = Settings(auth=AuthSettings(jwt_secret="s" * 32))
    app = create_app(settings, users=object())

    @app.get("/__test_error")
    def fail():
        raise RuntimeError("unexpected")

    response = TestClient(app, raise_server_exceptions=False).get("/__test_error")

    assert response.status_code == 500
    assert response.json()["code"] == "internal"
    assert response.json()["request_id"]
