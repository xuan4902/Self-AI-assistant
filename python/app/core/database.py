"""连接 PostgreSQL 和可选检索设施。

PostgreSQL 保存事实数据，Milvus 与 Elasticsearch 保存派生索引。Redis 当前
没有业务使用场景，因此这里只保留数据库和检索连接。
"""

from __future__ import annotations

from app.core.settings import Settings
from app.crud.store import PostgresStore
from app.services.hybrid_service import HybridIndex


def connect_postgres(settings: Settings) -> PostgresStore | None:
    """在 PostgreSQL 配置有效且可连接时返回数据仓储。"""
    return PostgresStore.connect(settings.postgres) if settings.postgres else None


def connect_hybrid_index(settings: Settings) -> HybridIndex | None:
    """按配置独立连接 Milvus 和 Elasticsearch。"""
    if not (getattr(settings, "elasticsearch", None) or getattr(settings, "milvus", None)):
        return None
    return HybridIndex.connect(settings)
