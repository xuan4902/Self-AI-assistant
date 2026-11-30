"""PostgreSQL adapter for the existing Go users table."""

from __future__ import annotations

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.errors import UniqueViolation

from app.core.security import AuthError, User


def build_conninfo(settings: dict) -> str:
    return make_conninfo(
        "",
        host=settings.get("host", "localhost"),
        port=settings.get("port", 5432),
        dbname=settings.get("database", "aiagent"),
        user=settings.get("user", "aiagent"),
        password=settings.get("password", ""),
    )


class PostgresUserRepository:
    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo

    def create(self, username: str, password_hash: str) -> User:
        try:
            with psycopg.connect(self.conninfo) as connection:
                row = connection.execute(
                    "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                    "RETURNING id, username, password_hash",
                    (username, password_hash),
                ).fetchone()
        except UniqueViolation as error:
            raise AuthError("user_exists", "用户名已存在") from error
        return User(id=row[0], username=row[1], password_hash=row[2])

    def find_by_username(self, username: str) -> User | None:
        with psycopg.connect(self.conninfo) as connection:
            row = connection.execute(
                "SELECT id, username, password_hash FROM users WHERE username = %s",
                (username,),
            ).fetchone()
        return None if row is None else User(id=row[0], username=row[1], password_hash=row[2])

    def touch_last_login(self, user_id: int) -> None:
        try:
            with psycopg.connect(self.conninfo) as connection:
                connection.execute("UPDATE users SET last_login_at = NOW() WHERE id = %s", (user_id,))
        except psycopg.Error:
            pass
