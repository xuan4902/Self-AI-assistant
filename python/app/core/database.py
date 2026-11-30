"""Connect existing PostgreSQL and optional search infrastructure.

The Go backend uses PostgreSQL as its source of truth. ``PostgresStore`` keeps
that schema and owns connection lifetimes. Redis has no current counterpart,
so this module has no Redis client yet.
"""

from __future__ import annotations

from app.core.settings import Settings
from app.crud.store import PostgresStore
from app.services.hybrid_service import HybridIndex


def connect_postgres(settings: Settings) -> PostgresStore | None:
    """Return a store when PostgreSQL is configured and reachable."""
    return PostgresStore.connect(settings.postgres) if settings.postgres else None


def connect_hybrid_index(settings: Settings) -> HybridIndex | None:
    """Attach Milvus and Elasticsearch independently when configured."""
    if not (getattr(settings, "elasticsearch", None) or getattr(settings, "milvus", None)):
        return None
    return HybridIndex.connect(settings)
