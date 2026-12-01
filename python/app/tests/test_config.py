from pathlib import Path

import pytest

from app.core.settings import load_config


def test_loads_existing_yaml_and_expands_jwt_secret(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s" * 32)
    settings = load_config(Path(__file__).resolve().parents[3] / "config" / "config.yaml")

    assert settings.server.port == 8090
    assert settings.auth.jwt_issuer == "agi-assistant"
    assert settings.auth.jwt_secret == "s" * 32


def test_rejects_short_jwt_secret(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("auth:\n  jwt_secret: short\n", encoding="utf-8")

    with pytest.raises(ValueError, match="32"):
        load_config(path)


def test_rejects_invalid_chunk_overlap(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        f"auth:\n  jwt_secret: {'s' * 32}\nrag:\n  chunk_size: 100\n  chunk_overlap: 120\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="chunk_overlap"):
        load_config(path)


def test_rejects_out_of_range_harness_retries(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        f"auth:\n  jwt_secret: {'s' * 32}\nharness:\n  max_retries: -1\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_config(path)

