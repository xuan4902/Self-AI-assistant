"""Load the existing Go YAML configuration for the Python service."""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator


class ServerSettings(BaseModel):
    port: int = 8090


class AuthSettings(BaseModel):
    jwt_secret: str
    jwt_issuer: str = "agi-assistant"
    jwt_ttl_hours: int = 168

    @field_validator("jwt_secret")
    @classmethod
    def validate_secret(cls, value: str) -> str:
        if len(value.encode("utf-8")) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        return value


class Settings(BaseModel):
    model_config = ConfigDict(extra="allow")

    server: ServerSettings = ServerSettings()
    auth: AuthSettings
    postgres: dict = {}


_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def load_config(path: Path) -> Settings:
    raw = path.read_text(encoding="utf-8")
    expanded = _VARIABLE.sub(lambda match: os.getenv(match.group(1), ""), raw)
    data = yaml.safe_load(expanded) or {}
    return Settings.model_validate(data)
