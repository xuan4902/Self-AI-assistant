"""用户仓储：读写 PostgreSQL 用户表和登录时间。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.errors import UniqueViolation

from app.core.security import AuthError, User


def build_conninfo(settings: dict) -> str:
    """从配置安全构造 PostgreSQL 连接信息。"""
    return make_conninfo(
        "",
        host=settings.get("host", "localhost"),
        port=settings.get("port", 5432),
        dbname=settings.get("database", "aiagent"),
        user=settings.get("user", "aiagent"),
        password=settings.get("password", ""),
    )


class PostgresUserRepository:
    """提供认证所需的用户读写操作。"""

    def __init__(self, conninfo: str) -> None:
        """保存 PostgreSQL 连接信息。"""
        self.conninfo = conninfo

    def create(self, username: str, password_hash: str) -> User:
        """创建用户，并把重名冲突转换为认证错误。"""
        try:
            with psycopg.connect(self.conninfo) as connection:
                row = connection.execute(
                    "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                    "RETURNING id, username, password_hash",
                    (username, password_hash),
                ).fetchone()
        except UniqueViolation as error:
            raise AuthError("user_exists", "用户名已存在") from error
        if row is None:
            raise RuntimeError("PostgreSQL INSERT RETURNING 未返回用户记录")
        return User(id=row[0], username=row[1], password_hash=row[2])

    def find_by_username(self, username: str) -> User | None:
        """按用户名查找认证信息。"""
        with psycopg.connect(self.conninfo) as connection:
            row = connection.execute(
                "SELECT id, username, password_hash FROM users WHERE username = %s",
                (username,),
            ).fetchone()
        return None if row is None else User(id=row[0], username=row[1], password_hash=row[2])

    def touch_last_login(self, user_id: int) -> None:
        """尽力更新最近登录时间，不影响登录主流程。"""
        try:
            with psycopg.connect(self.conninfo) as connection:
                connection.execute("UPDATE users SET last_login_at = NOW() WHERE id = %s", (user_id,))
        except psycopg.Error:
            pass


class SQLiteUserRepository:
    """为无容器的本地开发环境持久保存认证用户。"""

    def __init__(self, path: Path | str) -> None:
        """创建本地数据库和用户表。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL, last_login_at TEXT
            )""")

    def create(self, username: str, password_hash: str) -> User:
        """插入用户并映射用户名冲突。"""
        try:
            with sqlite3.connect(self.path) as connection:
                cursor = connection.execute("INSERT INTO users (username,password_hash) VALUES (?,?)", (username, password_hash))
                if cursor.lastrowid is None:
                    raise RuntimeError("SQLite 插入用户后未返回 rowid")
                return User(int(cursor.lastrowid), username, password_hash)
        except sqlite3.IntegrityError as error:
            raise AuthError("user_exists", "用户名已存在") from error

    def find_by_username(self, username: str) -> User | None:
        """按用户名读取本地凭据摘要。"""
        with sqlite3.connect(self.path) as connection:
            row = connection.execute("SELECT id,username,password_hash FROM users WHERE username=?", (username,)).fetchone()
        return User(*row) if row else None

    def touch_last_login(self, user_id: int) -> None:
        """更新最近登录时间。"""
        with sqlite3.connect(self.path) as connection:
            connection.execute("UPDATE users SET last_login_at=CURRENT_TIMESTAMP WHERE id=?", (user_id,))
