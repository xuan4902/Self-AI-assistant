"""工具审计与审批存储：内存模式用于测试，PostgreSQL 模式用于生产追溯。"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from threading import RLock
from typing import Any


def _now() -> str:
    """返回 UTC ISO 时间。"""
    return datetime.now(timezone.utc).isoformat()


class ToolAuditStore:
    """记录工具调用元数据、审批单和幂等结果，不保存用户原文。"""

    def __init__(self, store=None) -> None:
        """绑定可选 PostgreSQL 仓储，并建立所需表。"""
        self.store = store
        self._records: list[dict] = []
        self._approvals: dict[str, dict] = {}
        self._idempotent: dict[str, dict] = {}
        self._lock = RLock()
        if store is not None:
            self.bootstrap()

    def bootstrap(self) -> None:
        """创建审计、审批和幂等表。"""
        with self.store.connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS tool_audit (
                id BIGSERIAL PRIMARY KEY, request_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL, tool_name TEXT NOT NULL, status TEXT NOT NULL,
                error_class TEXT NOT NULL DEFAULT '', params_digest TEXT NOT NULL DEFAULT '',
                result_digest TEXT NOT NULL DEFAULT '', duration_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
                idempotency_key TEXT NOT NULL DEFAULT '', approval_id TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            connection.execute("CREATE INDEX IF NOT EXISTS tool_audit_user_idx ON tool_audit (user_id, created_at DESC)")
            connection.execute("""CREATE TABLE IF NOT EXISTS tool_approvals (
                approval_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                params_digest TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                decided_at TIMESTAMPTZ)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS tool_idempotency (
                user_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, tool_name TEXT NOT NULL,
                result JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, idempotency_key))""")
            # 旧版本主键只有 idempotency_key，会跨用户互相覆盖；迁移到联合主键。
            connection.execute("ALTER TABLE tool_idempotency DROP CONSTRAINT IF EXISTS tool_idempotency_pkey")
            connection.execute("ALTER TABLE tool_idempotency ADD PRIMARY KEY (user_id, idempotency_key)")

    def record(self, *, user_id: str, tool_name: str, status: str, request_id: str = "",
               run_id: str = "", error_class: str = "", params_digest: str = "",
               result_digest: str = "", duration_ms: float = 0.0,
               idempotency_key: str = "", approval_id: str = "") -> None:
        """追加一条脱敏后的调用审计。"""
        entry = {
            "user_id": str(user_id), "tool_name": tool_name, "status": status,
            "request_id": request_id, "run_id": run_id, "error_class": error_class,
            "params_digest": params_digest, "result_digest": result_digest,
            "duration_ms": duration_ms, "idempotency_key": idempotency_key,
            "approval_id": approval_id, "created_at": _now(),
        }
        if self.store is not None:
            with self.store.connection() as connection:
                connection.execute(
                    "INSERT INTO tool_audit (request_id,run_id,user_id,tool_name,status,error_class,params_digest,"
                    "result_digest,duration_ms,idempotency_key,approval_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (request_id, run_id, entry["user_id"], tool_name, status, error_class, params_digest,
                     result_digest, duration_ms, idempotency_key, approval_id),
                )
            return
        with self._lock:
            self._records.append(entry)

    def list(self, user_id: str, limit: int = 50) -> list[dict]:
        """按用户返回最近的调用审计。"""
        if self.store is not None:
            with self.store.connection() as connection:
                rows = connection.execute(
                    "SELECT id,tool_name,status,error_class,duration_ms,idempotency_key,approval_id,run_id,request_id,created_at "
                    "FROM tool_audit WHERE user_id=%s ORDER BY id DESC LIMIT %s", (str(user_id), int(limit)),
                ).fetchall()
            return [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()} for row in rows]
        with self._lock:
            return [dict(row) for row in self._records if row["user_id"] == str(user_id)][-limit:][::-1]

    def request_approval(self, user_id: str, tool_name: str, params_digest: str, run_id: str = "") -> str:
        """创建待审批单据并返回审批标识。"""
        approval_id = f"appr_{secrets.token_hex(10)}"
        record = {
            "approval_id": approval_id, "user_id": str(user_id), "tool_name": tool_name,
            "params_digest": params_digest, "run_id": run_id, "status": "pending", "created_at": _now(),
        }
        if self.store is not None:
            with self.store.connection() as connection:
                connection.execute(
                    "INSERT INTO tool_approvals (approval_id,user_id,tool_name,params_digest,run_id,status) "
                    "VALUES (%s,%s,%s,%s,%s,'pending')",
                    (approval_id, str(user_id), tool_name, params_digest, run_id),
                )
        else:
            with self._lock:
                self._approvals[approval_id] = record
        return approval_id

    def decide(self, approval_id: str, user_id: str, approved: bool) -> dict | None:
        """由单据所有者在 pending 状态下批准或拒绝。"""
        status = "approved" if approved else "denied"
        if self.store is not None:
            with self.store.connection() as connection:
                cursor = connection.execute(
                    "UPDATE tool_approvals SET status=%s,decided_at=NOW() "
                    "WHERE approval_id=%s AND user_id=%s AND status='pending'",
                    (status, approval_id, str(user_id)),
                )
                if cursor.rowcount != 1:
                    return None
            return self.get_approval(approval_id)
        with self._lock:
            record = self._approvals.get(approval_id)
            if record is None or record["user_id"] != str(user_id) or record["status"] != "pending":
                return None
            record["status"] = status
            record["decided_at"] = _now()
            return dict(record)

    def get_approval(self, approval_id: str) -> dict | None:
        """读取审批单当前状态。"""
        if self.store is not None:
            with self.store.connection() as connection:
                row = connection.execute(
                    "SELECT approval_id,user_id,tool_name,params_digest,run_id,status,created_at,decided_at "
                    "FROM tool_approvals WHERE approval_id=%s", (approval_id,),
                ).fetchone()
            return {key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()} if row else None
        with self._lock:
            record = self._approvals.get(approval_id)
            return dict(record) if record else None

    def get_idempotent(self, key: str, user_id: str) -> dict | None:
        """读取当前用户已完成的同键调用结果。"""
        if not key:
            return None
        if self.store is not None:
            with self.store.connection() as connection:
                row = connection.execute(
                    "SELECT result FROM tool_idempotency WHERE idempotency_key=%s AND user_id=%s",
                    (key, str(user_id)),
                ).fetchone()
            return row["result"] if row else None
        with self._lock:
            record = self._idempotent.get(key)
            if record is None or record["user_id"] != str(user_id):
                return None
            return dict(record["result"])

    def save_idempotent(self, key: str, user_id: str, tool_name: str, result: dict) -> None:
        """保存幂等结果；重复键由数据库主键或内存字典去重。"""
        if not key:
            return
        if self.store is not None:
            with self.store.connection() as connection:
                connection.execute(
                    "INSERT INTO tool_idempotency (idempotency_key,user_id,tool_name,result) VALUES (%s,%s,%s,%s::jsonb) "
                    "ON CONFLICT (user_id, idempotency_key) DO NOTHING",
                    (key, str(user_id), tool_name, json.dumps(result, ensure_ascii=False, default=str)),
                )
            return
        with self._lock:
            self._idempotent.setdefault(key, {"user_id": str(user_id), "tool_name": tool_name,
                                              "result": result, "created_at": _now()})


def digest_of(value: Any) -> str:
    """对参数或结果生成短摘要，审计日志不落入原文。"""
    import hashlib

    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
