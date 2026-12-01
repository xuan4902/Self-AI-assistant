from fastapi.testclient import TestClient

from app.core.container import build_services
from app.core.settings import AuthSettings, ServerSettings, Settings, UploadSettings
from app.main import create_app
from app.tests.test_full_api import MemoryUsers
from app.utils.file_parser import parse_pages


def _client(tmp_path, upload: UploadSettings | None = None):
    settings = Settings(server=ServerSettings(port=8090), auth=AuthSettings(jwt_secret="s" * 32),
                        upload=upload or UploadSettings())
    services = build_services(settings, tmp_path)
    client = TestClient(create_app(settings, MemoryUsers(), services))
    client.post("/api/auth/register", json={"username": "alice", "password": "secret-password"})
    token = client.post("/api/auth/login", json={"username": "alice", "password": "secret-password"}).json()["token"]
    return client, {"Authorization": f"Bearer {token}"}


def test_empty_and_oversized_message_are_rejected_before_business_layer(tmp_path):
    client, headers = _client(tmp_path)
    empty = client.post("/api/chat", headers=headers, json={"message": ""})
    blank = client.post("/api/chat", headers=headers, json={"message": "   "})
    too_long = client.post("/api/chat", headers=headers, json={"message": "x" * 4001})
    assert empty.status_code == 400
    assert blank.status_code == 400
    assert too_long.status_code == 413


def test_upload_size_and_suffix_are_enforced(tmp_path):
    client, headers = _client(tmp_path, UploadSettings(max_bytes=1024, allowed_suffixes=[".txt"]))
    too_large = client.post(
        "/api/upload", headers=headers,
        files={"file": ("big.txt", b"x" * 2048, "text/plain")},
    )
    bad_type = client.post(
        "/api/upload", headers=headers,
        files={"file": ("run.exe", b"x", "application/octet-stream")},
    )
    bad_mime = client.post(
        "/api/upload", headers=headers,
        files={"file": ("run.txt", b"x", "application/x-msdownload")},
    )
    assert too_large.status_code == 413
    assert bad_type.status_code == 400
    assert bad_mime.status_code == 400


def test_pdf_byte_limit_is_enforced():
    try:
        parse_pages("x.pdf", b"%PDF" + b"x" * 2048, max_bytes=1024)
    except ValueError as error:
        assert "too large" in str(error)
    else:
        raise AssertionError("oversized PDF must fail")
