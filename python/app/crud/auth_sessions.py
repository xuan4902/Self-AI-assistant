"""Refresh token 会话存储：哈希保存、支持轮换和撤销。"""

from __future__ import annotations

from datetime import datetime

import psycopg


class PostgresAuthSessions:
    """多实例共享的 refresh 会话表，轮换和撤销都在数据库事务内完成。"""

    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo
        with psycopg.connect(conninfo) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS auth_sessions (
                session_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                refresh_digest TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                revoked_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            connection.execute("CREATE INDEX IF NOT EXISTS auth_sessions_user_idx ON auth_sessions (user_id)")

    def create(self, session_id: str, user_id: int, digest: str, expires_at: datetime) -> None:
        with psycopg.connect(self.conninfo) as connection:
            connection.execute(
                "INSERT INTO auth_sessions (session_id,user_id,refresh_digest,expires_at) VALUES (%s,%s,%s,%s)",
                (session_id, user_id, digest, expires_at),
            )

    def rotate(self, session_id: str, old_digest: str, new_digest: str, expires_at: datetime) -> bool:
        with psycopg.connect(self.conninfo) as connection:
            row = connection.execute(
                "UPDATE auth_sessions SET refresh_digest=%s, expires_at=%s "
                "WHERE session_id=%s AND refresh_digest=%s AND revoked_at IS NULL AND expires_at > NOW() "
                "RETURNING session_id",
                (new_digest, expires_at, session_id, old_digest),
            ).fetchone()
        return row is not None

    def revoke(self, session_id: str) -> bool:
        with psycopg.connect(self.conninfo) as connection:
            row = connection.execute(
                "UPDATE auth_sessions SET revoked_at=NOW() WHERE session_id=%s AND revoked_at IS NULL RETURNING session_id",
                (session_id,),
            ).fetchone()
        return row is not None

    def active(self, session_id: str) -> bool:
        with psycopg.connect(self.conninfo) as connection:
            row = connection.execute(
                "SELECT 1 FROM auth_sessions WHERE session_id=%s AND revoked_at IS NULL AND expires_at > NOW()",
                (session_id,),
            ).fetchone()
        return row is not None
