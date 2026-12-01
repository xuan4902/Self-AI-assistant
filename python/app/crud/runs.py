"""Agent 运行记录：统一内存、SQLite 和 PostgreSQL 的任务、步骤与事件接口。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any

RUN_STATUSES = {"created", "planning", "running", "waiting_approval", "completed", "failed", "cancelled", "timed_out"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled", "timed_out"}


def _utc_now() -> str:
    """返回统一的 UTC ISO 时间字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any) -> Any:
    """把节点输出裁剪成可持久化的 JSON 结构。"""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class MemoryRunRepository:
    """在单进程开发模式保存运行计划、步骤和事件。"""

    def __init__(self) -> None:
        """初始化运行记录和并发锁。"""
        self._items: dict[str, dict] = {}
        self._steps: dict[str, list[dict]] = {}
        self._events: dict[str, list[dict]] = {}
        self._lock = RLock()

    def create(self, run_id: str, user_id: str, request_id: str = "", plan: dict | None = None) -> None:
        """登记一个运行中的用户任务。"""
        with self._lock:
            if run_id in self._items:
                raise ValueError("run already exists")
            now = _utc_now()
            self._items[run_id] = {
                "run_id": run_id, "user_id": str(user_id), "status": "running",
                "request_id": request_id, "plan": plan, "snapshot": None, "error": "",
                "created_at": now, "updated_at": now,
            }

    def set_status(self, run_id: str, user_id: str, status: str) -> bool:
        """按状态机更新任务状态；终态不可再次流转。"""
        if status not in RUN_STATUSES:
            raise ValueError("invalid run status")
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return False
            if item["status"] in TERMINAL_STATUSES:
                return False
            item["status"] = status
            item["updated_at"] = _utc_now()
            return True

    def finish(self, run_id: str, user_id: str, status: str) -> bool:
        """仅允许任务所有者写入终态。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError("invalid run status")
        return self.set_status(run_id, user_id, status)

    def get(self, run_id: str, user_id: str) -> dict | None:
        """按运行标识和用户查询任务状态。"""
        self.reap_stale()
        with self._lock:
            item = self._items.get(run_id)
            return self._public(item) if item and item["user_id"] == str(user_id) else None

    def save_plan(self, run_id: str, user_id: str, plan: dict) -> bool:
        """保存计划快照，并把运行状态推进到 planning。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return False
            item["plan"] = _json_safe(plan)
            if item["status"] not in TERMINAL_STATUSES:
                item["status"] = "planning"
            item["updated_at"] = _utc_now()
            return True

    def get_plan(self, run_id: str, user_id: str) -> dict | None:
        """读取当前用户可见的计划。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return None
            return item.get("plan")

    def record_step(self, run_id: str, user_id: str, node_id: str, status: str,
                    attempt: int = 0, error_class: str = "", duration_ms: float = 0.0,
                    idempotency_key: str = "", output: Any = None, error: str = "") -> None:
        """追加一条节点执行记录，用于恢复与故障复盘。"""
        with self._lock:
            if run_id not in self._items or self._items[run_id]["user_id"] != str(user_id):
                return
            self._steps.setdefault(run_id, []).append({
                "run_id": run_id, "node_id": node_id, "attempt": attempt, "status": status,
                "error_class": error_class, "duration_ms": duration_ms,
                "idempotency_key": idempotency_key, "output": _json_safe(output),
                "error": error, "created_at": _utc_now(),
            })

    def record_event(self, run_id: str, event_type: str, payload: dict | None = None, user_id: str = "") -> None:
        """追加运行事件；调用方可省略用户标识，由仓储使用任务所有者。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None:
                return
            if user_id and item["user_id"] != str(user_id):
                return
            events = self._events.setdefault(run_id, [])
            events.append({"run_id": run_id, "seq": len(events) + 1, "event_type": event_type,
                           "payload": _json_safe(payload or {}), "created_at": _utc_now()})

    def get_steps(self, run_id: str, user_id: str) -> list[dict]:
        """按所有者读取节点执行记录。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return []
            return [dict(row) for row in self._steps.get(run_id, [])]

    def get_events(self, run_id: str, user_id: str) -> list[dict]:
        """按所有者读取运行事件。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return []
            return [dict(row) for row in self._events.get(run_id, [])]

    def save_snapshot(self, run_id: str, user_id: str, snapshot: dict) -> bool:
        """保存运行快照，供状态接口和恢复逻辑读取。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id):
                return False
            item["snapshot"] = _json_safe(snapshot)
            item["updated_at"] = _utc_now()
            return True

    def get_snapshot(self, run_id: str, user_id: str) -> dict | None:
        """读取运行快照。"""
        with self._lock:
            item = self._items.get(run_id)
            return item.get("snapshot") if item and item["user_id"] == str(user_id) else None

    def reopen(self, run_id: str, user_id: str) -> bool:
        """允许失败、超时或待审批的运行显式恢复为 running。"""
        with self._lock:
            item = self._items.get(run_id)
            if item is None or item["user_id"] != str(user_id) or item["status"] not in {"failed", "timed_out", "waiting_approval"}:
                return False
            item["status"] = "running"
            item["updated_at"] = _utc_now()
            return True

    def list_runs(self, user_id: str, limit: int = 20) -> list[dict]:
        """按更新时间倒序列出当前用户的运行。"""
        with self._lock:
            rows = [self._public(item) for item in self._items.values() if item["user_id"] == str(user_id)]
        return sorted(rows, key=lambda item: item["updated_at"], reverse=True)[:limit]

    def heartbeat(self, run_id: str, user_id: str) -> None:
        """刷新活跃任务的最后活动时间。"""
        with self._lock:
            item = self._items.get(run_id)
            if item and item["user_id"] == str(user_id) and item["status"] not in TERMINAL_STATUSES:
                item["updated_at"] = _utc_now()

    def reap_stale(self, stale_after_seconds: int = 300, now: datetime | None = None) -> None:
        """把超过租期且无心跳的任务标记为超时。"""
        current = now or datetime.now(timezone.utc)
        with self._lock:
            for item in self._items.values():
                if item["status"] in {"running", "planning", "waiting_approval"} and \
                        datetime.fromisoformat(item["updated_at"]) < current - timedelta(seconds=stale_after_seconds):
                    item["status"] = "timed_out"
                    item["updated_at"] = current.isoformat()

    @staticmethod
    def _public(item: dict) -> dict:
        """返回不包含内部可变引用的运行记录副本。"""
        return {key: value for key, value in item.items() if key != "plan"} | {"has_plan": bool(item.get("plan"))}


class SQLiteRunRepository(MemoryRunRepository):
    """把运行记录写入 SQLite，使本地开发模式也能跨进程恢复。"""

    def __init__(self, path: Path | str) -> None:
        """建立 SQLite 表并复用内存实现的状态规则。"""
        super().__init__()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, plan_json TEXT, snapshot_json TEXT, error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_run_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, user_id TEXT NOT NULL,
                node_id TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
                error_class TEXT NOT NULL DEFAULT '', duration_ms REAL NOT NULL DEFAULT 0,
                idempotency_key TEXT NOT NULL DEFAULT '', output_json TEXT, error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_run_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
                event_type TEXT NOT NULL, payload_json TEXT, created_at TEXT NOT NULL)""")

    def create(self, run_id: str, user_id: str, request_id: str = "", plan: dict | None = None) -> None:
        """写入新的运行记录。"""
        now = _utc_now()
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "INSERT INTO agent_runs (run_id,user_id,request_id,status,plan_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, str(user_id), request_id, "running", json.dumps(plan, ensure_ascii=False) if plan else None, now, now),
            )

    def set_status(self, run_id: str, user_id: str, status: str) -> bool:
        """以当前状态为条件更新，防止终态被覆盖。"""
        if status not in RUN_STATUSES:
            raise ValueError("invalid run status")
        with sqlite3.connect(self.path) as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET status=?,updated_at=? WHERE run_id=? AND user_id=? AND status NOT IN ('completed','failed','cancelled','timed_out')",
                (status, _utc_now(), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def get(self, run_id: str, user_id: str) -> dict | None:
        """读取运行记录并补充步骤数量。"""
        self.reap_stale()
        with sqlite3.connect(self.path) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM agent_runs WHERE run_id=? AND user_id=?", (run_id, str(user_id))).fetchone()
            if row is None:
                return None
            step_count = connection.execute("SELECT COUNT(*) FROM agent_run_steps WHERE run_id=?", (run_id,)).fetchone()[0]
        result = dict(row)
        result["has_plan"] = bool(result.pop("plan_json", None))
        result["step_count"] = int(step_count)
        return result

    def save_plan(self, run_id: str, user_id: str, plan: dict) -> bool:
        """保存计划并推进状态。"""
        with sqlite3.connect(self.path) as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET plan_json=?,updated_at=?,"
                "status=CASE WHEN status IN ('completed','failed','cancelled','timed_out') THEN status ELSE 'planning' END "
                "WHERE run_id=? AND user_id=?",
                (json.dumps(_json_safe(plan), ensure_ascii=False), _utc_now(), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def get_plan(self, run_id: str, user_id: str) -> dict | None:
        """读取计划 JSON。"""
        with sqlite3.connect(self.path) as connection:
            row = connection.execute("SELECT plan_json FROM agent_runs WHERE run_id=? AND user_id=?", (run_id, str(user_id))).fetchone()
        if row is None or not row[0]:
            return None
        return json.loads(row[0])

    def record_step(self, run_id: str, user_id: str, node_id: str, status: str,
                    attempt: int = 0, error_class: str = "", duration_ms: float = 0.0,
                    idempotency_key: str = "", output: Any = None, error: str = "") -> None:
        """写入节点执行记录。"""
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "INSERT INTO agent_run_steps (run_id,user_id,node_id,attempt,status,error_class,duration_ms,"
                "idempotency_key,output_json,error,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, str(user_id), node_id, attempt, status, error_class, duration_ms,
                 idempotency_key, json.dumps(_json_safe(output), ensure_ascii=False), error, _utc_now()),
            )

    def get_steps(self, run_id: str, user_id: str) -> list[dict]:
        """按所有者读取执行记录。"""
        with sqlite3.connect(self.path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM agent_run_steps WHERE run_id=? AND user_id=? ORDER BY id", (run_id, str(user_id)),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["output"] = json.loads(item.pop("output_json") or "null")
            result.append(item)
        return result

    def record_event(self, run_id: str, event_type: str, payload: dict | None = None, user_id: str = "") -> None:
        """追加运行事件，序号按 run 递增。"""
        with sqlite3.connect(self.path) as connection:
            if user_id:
                owner = connection.execute("SELECT user_id FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
                if owner is None or owner[0] != str(user_id):
                    return
            seq = connection.execute("SELECT COALESCE(MAX(seq),0)+1 FROM agent_run_events WHERE run_id=?", (run_id,)).fetchone()[0]
            connection.execute(
                "INSERT INTO agent_run_events (run_id,seq,event_type,payload_json,created_at) VALUES (?,?,?,?,?)",
                (run_id, seq, event_type, json.dumps(_json_safe(payload or {}), ensure_ascii=False), _utc_now()),
            )

    def get_events(self, run_id: str, user_id: str) -> list[dict]:
        """读取事件流。"""
        with sqlite3.connect(self.path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM agent_run_events WHERE run_id=? ORDER BY seq", (run_id,),
            ).fetchall()
            owner = connection.execute("SELECT user_id FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
        if owner is None or owner[0] != str(user_id):
            return []
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            result.append(item)
        return result

    def save_snapshot(self, run_id: str, user_id: str, snapshot: dict) -> bool:
        """保存快照 JSON。"""
        with sqlite3.connect(self.path) as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET snapshot_json=?,updated_at=? WHERE run_id=? AND user_id=?",
                (json.dumps(_json_safe(snapshot), ensure_ascii=False), _utc_now(), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def get_snapshot(self, run_id: str, user_id: str) -> dict | None:
        """读取快照 JSON。"""
        with sqlite3.connect(self.path) as connection:
            row = connection.execute("SELECT snapshot_json FROM agent_runs WHERE run_id=? AND user_id=?", (run_id, str(user_id))).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def reopen(self, run_id: str, user_id: str) -> bool:
        """允许失败、超时或待审批的运行显式恢复。"""
        with sqlite3.connect(self.path) as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET status='running',updated_at=? WHERE run_id=? AND user_id=? "
                "AND status IN ('failed','timed_out','waiting_approval','planning','running')",
                (_utc_now(), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def list_runs(self, user_id: str, limit: int = 20) -> list[dict]:
        """列出当前用户最近运行。"""
        with sqlite3.connect(self.path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT run_id,user_id,request_id,status,created_at,updated_at FROM agent_runs WHERE user_id=? ORDER BY updated_at DESC LIMIT ?",
                (str(user_id), int(limit)),
            ).fetchall()
        return [dict(row) | {"has_plan": True} for row in rows]

    def heartbeat(self, run_id: str, user_id: str) -> None:
        """刷新租期。"""
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE agent_runs SET updated_at=? WHERE run_id=? AND user_id=? AND status NOT IN ('completed','failed','cancelled','timed_out')",
                (_utc_now(), run_id, str(user_id)),
            )

    def reap_stale(self, stale_after_seconds: int = 300, now: datetime | None = None) -> None:
        """把超过租期的运行标记为超时。"""
        current = (now or datetime.now(timezone.utc)) - timedelta(seconds=stale_after_seconds)
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE agent_runs SET status='timed_out',updated_at=? WHERE status IN ('running','planning','waiting_approval') AND updated_at<?",
                (_utc_now(), current.isoformat()),
            )


class PostgresRunRepository:
    """把任务、步骤和事件保存到 PostgreSQL，供多实例查询和重启后恢复。"""

    def __init__(self, store) -> None:
        """复用业务仓储的数据库连接。"""
        self.store = store
        self.bootstrap()

    def bootstrap(self) -> None:
        """初始化运行状态、步骤和事件表。"""
        with self.store.connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_runs (
                run_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, plan JSONB, snapshot JSONB, error TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            connection.execute("ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS request_id TEXT NOT NULL DEFAULT ''")
            connection.execute("ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS plan JSONB")
            connection.execute("ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS snapshot JSONB")
            connection.execute("ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS error TEXT NOT NULL DEFAULT ''")
            connection.execute("ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_status_check")
            connection.execute("""ALTER TABLE agent_runs ADD CONSTRAINT agent_runs_status_check CHECK
                (status IN ('created','planning','running','waiting_approval','completed','failed','cancelled','timed_out'))""")
            connection.execute("CREATE INDEX IF NOT EXISTS agent_runs_user_created_idx ON agent_runs (user_id, created_at DESC)")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_run_steps (
                id BIGSERIAL PRIMARY KEY, run_id TEXT NOT NULL, user_id TEXT NOT NULL, node_id TEXT NOT NULL,
                attempt INT NOT NULL DEFAULT 0, status TEXT NOT NULL, error_class TEXT NOT NULL DEFAULT '',
                duration_ms DOUBLE PRECISION NOT NULL DEFAULT 0, idempotency_key TEXT NOT NULL DEFAULT '',
                output JSONB, error TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            connection.execute("CREATE INDEX IF NOT EXISTS agent_run_steps_run_idx ON agent_run_steps (run_id, id)")
            connection.execute("""CREATE TABLE IF NOT EXISTS agent_run_events (
                id BIGSERIAL PRIMARY KEY, run_id TEXT NOT NULL, seq INT NOT NULL,
                event_type TEXT NOT NULL, payload JSONB NOT NULL DEFAULT '{}', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            connection.execute("CREATE INDEX IF NOT EXISTS agent_run_events_run_idx ON agent_run_events (run_id, seq)")
            # 历史重复事件先清理，再补唯一约束；序号由 advisory lock 串行化。
            connection.execute(
                "DELETE FROM agent_run_events AS older USING agent_run_events AS newer "
                "WHERE older.run_id=newer.run_id AND older.seq=newer.seq AND older.id<newer.id"
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS agent_run_events_run_seq_uidx ON agent_run_events (run_id, seq)"
            )

    def create(self, run_id: str, user_id: str, request_id: str = "", plan: dict | None = None) -> None:
        """写入运行中的任务。"""
        with self.store.connection() as connection:
            connection.execute(
                "INSERT INTO agent_runs (run_id,user_id,request_id,status,plan) VALUES (%s,%s,%s,'running',%s::jsonb)",
                (run_id, str(user_id), request_id, json.dumps(_json_safe(plan), ensure_ascii=False) if plan else None),
            )

    def set_status(self, run_id: str, user_id: str, status: str) -> bool:
        """只允许非终态任务流转。"""
        if status not in RUN_STATUSES:
            raise ValueError("invalid run status")
        with self.store.connection() as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET status=%s,updated_at=NOW() WHERE run_id=%s AND user_id=%s "
                "AND status NOT IN ('completed','failed','cancelled','timed_out')",
                (status, run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def finish(self, run_id: str, user_id: str, status: str) -> bool:
        """仅允许任务所有者写入终态。"""
        if status not in TERMINAL_STATUSES:
            raise ValueError("invalid run status")
        return self.set_status(run_id, user_id, status)

    def get(self, run_id: str, user_id: str) -> dict | None:
        """查询当前用户可见的任务状态。"""
        self.reap_stale()
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT run_id,user_id,request_id,status,created_at,updated_at,(plan IS NOT NULL) AS has_plan FROM agent_runs "
                "WHERE run_id=%s AND user_id=%s", (run_id, str(user_id)),
            ).fetchone()
        if row is None:
            return None
        return {key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()}

    def save_plan(self, run_id: str, user_id: str, plan: dict) -> bool:
        """保存计划并推进状态。"""
        with self.store.connection() as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET plan=%s::jsonb,updated_at=NOW(),"
                "status=CASE WHEN status IN ('completed','failed','cancelled','timed_out') THEN status ELSE 'planning' END "
                "WHERE run_id=%s AND user_id=%s",
                (json.dumps(_json_safe(plan), ensure_ascii=False), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def get_plan(self, run_id: str, user_id: str) -> dict | None:
        """读取计划 JSON。"""
        with self.store.connection() as connection:
            row = connection.execute("SELECT plan FROM agent_runs WHERE run_id=%s AND user_id=%s", (run_id, str(user_id))).fetchone()
        return row["plan"] if row else None

    def record_step(self, run_id: str, user_id: str, node_id: str, status: str,
                    attempt: int = 0, error_class: str = "", duration_ms: float = 0.0,
                    idempotency_key: str = "", output: Any = None, error: str = "") -> None:
        """写入节点执行记录。"""
        with self.store.connection() as connection:
            connection.execute(
                "INSERT INTO agent_run_steps (run_id,user_id,node_id,attempt,status,error_class,duration_ms,"
                "idempotency_key,output,error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)",
                (run_id, str(user_id), node_id, attempt, status, error_class, duration_ms,
                 idempotency_key, json.dumps(_json_safe(output), ensure_ascii=False), error),
            )

    def get_steps(self, run_id: str, user_id: str) -> list[dict]:
        """读取节点执行记录。"""
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT id,node_id,attempt,status,error_class,duration_ms,idempotency_key,output,error,created_at "
                "FROM agent_run_steps WHERE run_id=%s AND user_id=%s ORDER BY id", (run_id, str(user_id)),
            ).fetchall()
        return [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()} for row in rows]

    def record_event(self, run_id: str, event_type: str, payload: dict | None = None, user_id: str = "") -> None:
        """追加运行事件；同一 run 的序号用事务级 advisory lock 串行分配。"""
        with self.store.connection() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (run_id,))
            seq_row = connection.execute(
                "SELECT COALESCE(MAX(seq),0)+1 AS seq FROM agent_run_events WHERE run_id=%s", (run_id,),
            ).fetchone()
            connection.execute(
                "INSERT INTO agent_run_events (run_id,seq,event_type,payload) VALUES (%s,%s,%s,%s::jsonb)",
                (run_id, int(seq_row["seq"]), event_type, json.dumps(_json_safe(payload or {}), ensure_ascii=False)),
            )

    def get_events(self, run_id: str, user_id: str) -> list[dict]:
        """读取当前用户可见的事件。"""
        with self.store.connection() as connection:
            owner = connection.execute("SELECT user_id FROM agent_runs WHERE run_id=%s", (run_id,)).fetchone()
            if owner is None or str(owner["user_id"]) != str(user_id):
                return []
            rows = connection.execute(
                "SELECT seq,event_type,payload,created_at FROM agent_run_events WHERE run_id=%s ORDER BY seq", (run_id,),
            ).fetchall()
        return [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()} for row in rows]

    def save_snapshot(self, run_id: str, user_id: str, snapshot: dict) -> bool:
        """保存快照。"""
        with self.store.connection() as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET snapshot=%s::jsonb,updated_at=NOW() WHERE run_id=%s AND user_id=%s",
                (json.dumps(_json_safe(snapshot), ensure_ascii=False), run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def get_snapshot(self, run_id: str, user_id: str) -> dict | None:
        """读取快照。"""
        with self.store.connection() as connection:
            row = connection.execute("SELECT snapshot FROM agent_runs WHERE run_id=%s AND user_id=%s", (run_id, str(user_id))).fetchone()
        return row["snapshot"] if row else None

    def reopen(self, run_id: str, user_id: str) -> bool:
        """允许失败、超时或待审批的运行显式恢复。"""
        with self.store.connection() as connection:
            cursor = connection.execute(
                "UPDATE agent_runs SET status='running',updated_at=NOW() WHERE run_id=%s AND user_id=%s "
                "AND status IN ('failed','timed_out','waiting_approval','planning','running')",
                (run_id, str(user_id)),
            )
            return cursor.rowcount == 1

    def list_runs(self, user_id: str, limit: int = 20) -> list[dict]:
        """列出最近运行。"""
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT run_id,status,request_id,created_at,updated_at FROM agent_runs WHERE user_id=%s "
                "ORDER BY updated_at DESC LIMIT %s", (str(user_id), int(limit)),
            ).fetchall()
        return [{key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()} | {"has_plan": True} for row in rows]

    def heartbeat(self, run_id: str, user_id: str) -> None:
        """更新当前任务租期。"""
        with self.store.connection() as connection:
            connection.execute(
                "UPDATE agent_runs SET updated_at=NOW() WHERE run_id=%s AND user_id=%s "
                "AND status NOT IN ('completed','failed','cancelled','timed_out')",
                (run_id, str(user_id)),
            )

    def reap_stale(self, stale_after_seconds: int = 300) -> None:
        """将超过租期的遗留运行标记为超时。"""
        with self.store.connection() as connection:
            connection.execute(
                "UPDATE agent_runs SET status='timed_out',updated_at=NOW() "
                "WHERE status IN ('running','planning','waiting_approval') AND updated_at < NOW() - (%s * INTERVAL '1 second')",
                (stale_after_seconds,),
            )
