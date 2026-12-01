"""读取 YAML 配置，并展开其中引用的环境变量。"""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ServerSettings(BaseModel):
    port: int = Field(default=8090, ge=1, le=65535)


class RagRewriteSettings(BaseModel):
    """多查询改写的开关与目标条数。"""
    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    num_queries: int = Field(default=3, ge=1, le=10)


class RagRerankSettings(BaseModel):
    """精排开关与候选预览长度。"""
    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    preview_len: int = Field(default=200, ge=40, le=2000)


class RagSettings(BaseModel):
    """分块、召回和混合检索参数。"""
    model_config = ConfigDict(extra="allow")

    chunk_size: int = Field(default=200, ge=20, le=4000)
    chunk_overlap: int = Field(default=50, ge=0, le=2000)
    top_k: int = Field(default=3, ge=1, le=50)
    rrf_constant_k: int = Field(default=60, ge=1)
    semantic_weight: float = Field(default=0.7, ge=0.0, le=1.0)
    enable_hybrid_search: bool = False
    rag_milvus_dim: int = Field(default=2048, ge=16)
    rewrite: RagRewriteSettings = RagRewriteSettings()
    rerank: RagRerankSettings = RagRerankSettings()

    @model_validator(mode="after")
    def validate_overlap(self):
        """重叠长度必须小于分块长度，否则切分会死循环。"""
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("rag.chunk_overlap must be smaller than chunk_size")
        return self


class ConsolidationSettings(BaseModel):
    """记忆合并、衰减与淘汰阈值。"""
    model_config = ConfigDict(extra="allow")

    similarity_threshold: float = Field(default=0.8, ge=0.0, le=1.0)
    dedup_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    ttl_days: int = Field(default=30, ge=1)
    decay_rate: float = Field(default=0.995, gt=0.0, le=1.0)
    min_importance: float = Field(default=0.3, ge=0.0, le=1.0)
    trigger_interval: int = Field(default=5, ge=1)


class MemorySettings(BaseModel):
    """短期窗口、长期召回预算和治理参数。"""
    model_config = ConfigDict(extra="allow")

    short_term_max_turns: int = Field(default=5, ge=1)
    long_term_top_k: int = Field(default=3, ge=1, le=50)
    max_items: int = Field(default=200, ge=1)
    max_tokens: int = Field(default=800, ge=100)
    consolidation: ConsolidationSettings = ConsolidationSettings()


class HarnessSettings(BaseModel):
    """Agent 运行时的重试、超时和计划上限。"""
    model_config = ConfigDict(extra="allow")

    max_retries: int = Field(default=3, ge=0, le=10)
    retry_delay_ms: int = Field(default=200, ge=0, le=60000)
    step_timeout_ms: int = Field(default=5000, ge=100, le=600000)
    max_iterations: int = Field(default=5, ge=1, le=20)
    max_total_ms: int = Field(default=120000, ge=1000, le=3600000)
    max_plan_steps: int = Field(default=8, ge=1, le=20)
    max_answer_chars: int = Field(default=8000, ge=500)


class ToolsSettings(BaseModel):
    """工具白名单、审批清单与稳定性阈值。"""
    model_config = ConfigDict(extra="allow")

    remote_allowed_hosts: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=10, ge=1, le=120)
    allowed_tools: list[str] = Field(default_factory=list)
    denied_tools: list[str] = Field(default_factory=list)
    approval_tools: list[str] = Field(default_factory=list)
    failure_threshold: int = Field(default=5, ge=1)
    cooldown_seconds: int = Field(default=30, ge=1)
    max_concurrency: int = Field(default=4, ge=1, le=64)


class AuthSettings(BaseModel):
    jwt_secret: str
    jwt_issuer: str = "agi-assistant"
    jwt_ttl_hours: int = 168
    login_limit: int = Field(default=10, ge=1)
    login_window_seconds: int = Field(default=60, ge=1)

    @field_validator("jwt_secret")
    @classmethod
    def validate_secret(cls, value: str) -> str:
        """拒绝长度不足的 JWT 签名密钥。"""
        if len(value.encode("utf-8")) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        return value


class RateLimitSettings(BaseModel):
    """限制单个调用者在时间窗口内的聊天请求数。"""
    limit: int = Field(default=30, ge=1)
    window_seconds: int = Field(default=60, ge=1)


class RedisSettings(BaseModel):
    """多实例共享限流的 Redis 连接；未启用时保持单进程模式。"""
    enabled: bool = False
    url: str = ""


class CorsSettings(BaseModel):
    """明确列出允许的前端来源，不使用通配符加凭证的组合。"""
    origins: list[str] = Field(default_factory=list)


class UploadSettings(BaseModel):
    """上传入口的硬边界：大小、页数、解析超时和扩展名白名单。"""

    max_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    max_pages: int = Field(default=200, ge=1, le=2000)
    parse_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    allowed_suffixes: list[str] = Field(default_factory=lambda: [".pdf", ".txt", ".md"])
    allowed_content_types: list[str] = Field(default_factory=lambda: [
        "application/pdf", "text/plain", "text/markdown", "application/octet-stream",
    ])


class Settings(BaseModel):
    model_config = ConfigDict(extra="allow")

    server: ServerSettings = ServerSettings()
    auth: AuthSettings
    postgres: dict = {}
    rate_limit: RateLimitSettings = RateLimitSettings()
    redis: RedisSettings = RedisSettings()
    cors: CorsSettings = CorsSettings()
    rag: RagSettings = RagSettings()
    memory: MemorySettings = MemorySettings()
    harness: HarnessSettings = HarnessSettings()
    tools: ToolsSettings = ToolsSettings()
    upload: UploadSettings = UploadSettings()


_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def load_config(path: Path) -> Settings:
    """读取 YAML 文件、展开环境变量并校验配置。"""
    raw = path.read_text(encoding="utf-8")
    expanded = _VARIABLE.sub(lambda match: os.getenv(match.group(1), ""), raw)
    data = yaml.safe_load(expanded) or {}
    return Settings.model_validate(data)
