"""PostgreSQL 数据仓储：沿用现有表结构保存业务事实数据。"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from app.crud.users import build_conninfo


def _id(prefix: str) -> str:
    """生成带业务前缀的随机标识。"""
    return f"{prefix}_{secrets.token_hex(8)}"


class PostgresStore:
    """集中读写文档、RAG、记忆、投影事件和 Skill 数据。"""

    def __init__(self, conninfo: str) -> None:
        """保存 PostgreSQL 连接信息。"""
        self.conninfo = conninfo

    @classmethod
    def connect(cls, settings: dict) -> "PostgresStore | None":
        """探测数据库连接，成功后初始化所需表。"""
        conninfo = build_conninfo(settings)
        try:
            with psycopg.connect(conninfo, connect_timeout=2) as connection:
                connection.execute("SELECT 1")
        except psycopg.Error:
            return None
        store = cls(conninfo)
        store.bootstrap()
        return store

    def connection(self):
        """创建按字典返回查询结果的数据库连接。"""
        return psycopg.connect(self.conninfo, row_factory=dict_row)

    def bootstrap(self) -> None:
        """创建运行所需的数据表和约束。"""
        statements = [
            """CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW(), last_login_at TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS user_preferences (
                user_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (user_id, key))""",
            """CREATE TABLE IF NOT EXISTS chat_history (
                id SERIAL PRIMARY KEY, role TEXT NOT NULL, content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT NOW(), user_id TEXT NOT NULL DEFAULT 'legacy')""",
            """CREATE TABLE IF NOT EXISTS task_snapshots (
                task_id TEXT PRIMARY KEY, state JSONB NOT NULL, created_at TIMESTAMP DEFAULT NOW(),
                user_id TEXT NOT NULL DEFAULT 'legacy')""",
            """CREATE TABLE IF NOT EXISTS long_term_memory (
                id SERIAL PRIMARY KEY, content TEXT NOT NULL, importance FLOAT NOT NULL DEFAULT 0.5,
                embedding JSONB, created_at TIMESTAMP DEFAULT NOW(), last_accessed TIMESTAMP DEFAULT NOW(),
                category TEXT NOT NULL DEFAULT 'general', tags TEXT[] NOT NULL DEFAULT '{}', slot_hint TEXT,
                quarantined BOOLEAN NOT NULL DEFAULT FALSE, quarantine_reason TEXT,
                superseded BOOLEAN NOT NULL DEFAULT FALSE, superseded_at TIMESTAMP,
                supersedes INT[] NOT NULL DEFAULT '{}', user_id TEXT NOT NULL DEFAULT 'legacy',
                version BIGINT NOT NULL DEFAULT 1, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_at TIMESTAMPTZ, content_hash TEXT NOT NULL DEFAULT '',
                embedding_model TEXT NOT NULL DEFAULT '', embedding_revision TEXT NOT NULL DEFAULT '')""",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'legacy'",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS confidence FLOAT NOT NULL DEFAULT 0.6",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS source_trust TEXT NOT NULL DEFAULT 'user'",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS valid_until TIMESTAMPTZ",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS last_confirmed TIMESTAMPTZ",
            "ALTER TABLE long_term_memory ADD COLUMN IF NOT EXISTS conflict_group TEXT NOT NULL DEFAULT ''",
            """CREATE TABLE IF NOT EXISTS rag_chunks (
                id BIGSERIAL PRIMARY KEY, doc_hash TEXT NOT NULL, chunk_idx INT NOT NULL,
                content TEXT NOT NULL, embedding JSONB, created_at TIMESTAMP DEFAULT NOW(),
                parent_content TEXT, document_id TEXT, version_id TEXT, section TEXT,
                UNIQUE(doc_hash, chunk_idx))""",
            "ALTER TABLE rag_chunks ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE rag_chunks ADD COLUMN IF NOT EXISTS page INT NOT NULL DEFAULT 1",
            "ALTER TABLE rag_chunks ADD COLUMN IF NOT EXISTS start_offset INT NOT NULL DEFAULT 0",
            """CREATE TABLE IF NOT EXISTS rag_index_jobs (
                id BIGSERIAL PRIMARY KEY, doc_hash TEXT NOT NULL, user_id TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL, payload JSONB NOT NULL DEFAULT '[]'::jsonb,
                generation TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                attempts INT NOT NULL DEFAULT 0, available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                locked_at TIMESTAMPTZ, locked_by TEXT, processed_at TIMESTAMPTZ, last_error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(doc_hash, action, generation),
                CONSTRAINT rag_index_jobs_action_check CHECK (action IN ('index', 'delete')),
                CONSTRAINT rag_index_jobs_status_check CHECK (status IN ('pending', 'processing', 'processed', 'dead'))
            )""",
            "CREATE INDEX IF NOT EXISTS idx_rag_index_jobs_claim ON rag_index_jobs (status, available_at, id)",
            """CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, doc_type TEXT NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL, created_by TEXT NOT NULL, created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW())""",
            """CREATE TABLE IF NOT EXISTS document_versions (
                id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                version INT NOT NULL, content_md TEXT NOT NULL, summary TEXT, metadata JSONB,
                created_at TIMESTAMP DEFAULT NOW(), UNIQUE(document_id, version))""",
            """UPDATE rag_chunks AS chunk SET user_id=doc.created_by
                FROM documents AS doc WHERE chunk.document_id=doc.id AND chunk.user_id=''
                AND doc.created_by ~ '^[0-9]+$'""",
            """CREATE TABLE IF NOT EXISTS installed_skills (
                user_id TEXT NOT NULL, skill_id TEXT NOT NULL, name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT 'office',
                source TEXT NOT NULL, source_url TEXT, invocation TEXT NOT NULL DEFAULT 'prompt',
                endpoint TEXT, prompt_template TEXT, params JSONB NOT NULL DEFAULT '[]',
                enabled BOOLEAN NOT NULL DEFAULT FALSE, installed_at TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (user_id, skill_id))""",
            """CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '新对话',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
            "CREATE INDEX IF NOT EXISTS idx_conversations_user ON conversations (user_id, updated_at DESC)",
            """CREATE TABLE IF NOT EXISTS conversation_messages (
                id BIGSERIAL PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT '',
                meta JSONB NOT NULL DEFAULT '{}'::jsonb, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT conversation_messages_role_check CHECK (role IN ('user', 'assistant', 'system')) )""",
            "CREATE INDEX IF NOT EXISTS idx_conversation_messages ON conversation_messages (conversation_id, id)",
            """CREATE TABLE IF NOT EXISTS memory_outbox (
                id BIGSERIAL PRIMARY KEY, event_id UUID NOT NULL UNIQUE, aggregate_id BIGINT NOT NULL,
                user_id TEXT NOT NULL, aggregate_version BIGINT NOT NULL, event_type TEXT NOT NULL,
                target TEXT NOT NULL, payload JSONB NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', attempts INT NOT NULL DEFAULT 0,
                available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), locked_at TIMESTAMPTZ,
                locked_by TEXT, processed_at TIMESTAMPTZ, last_error TEXT,
                repair_dedupe_key TEXT UNIQUE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT memory_outbox_status_check
                    CHECK (status IN ('pending', 'processing', 'processed', 'dead')),
                CONSTRAINT memory_outbox_target_check
                    CHECK (target IN ('milvus', 'neo4j', 'ltm_cache')))""",
        ]
        with self.connection() as connection:
            for statement in statements:
                connection.execute(statement)

    # RAG 分块
    def load_rag_chunks(self) -> list[dict]:
        """按写入顺序加载全部 RAG 分块；仅用于小数据集本地降级。"""
        with self.connection() as connection:
            return list(connection.execute(
                "SELECT doc_hash, chunk_idx, content, COALESCE(parent_content, '') parent_content, "
                "COALESCE(document_id, '') document_id, COALESCE(version_id, '') version_id, "
                "COALESCE(section, '') section, COALESCE(user_id, '') user_id, "
                "COALESCE(page, 1) page, COALESCE(start_offset, 0) start_offset FROM rag_chunks ORDER BY id"
            ).fetchall())

    def list_rag_chunks(self, user_id: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
        """分页读取分块摘要，避免 /api/status 把整个知识库塞进响应。"""
        where = "" if user_id is None else "WHERE user_id=%s"
        params: tuple = () if user_id is None else (str(user_id),)
        with self.connection() as connection:
            return list(connection.execute(
                "SELECT id, doc_hash, chunk_idx, content, COALESCE(parent_content, '') parent_content, "
                "COALESCE(document_id, '') document_id, COALESCE(version_id, '') version_id, "
                "COALESCE(section, '') section, COALESCE(user_id, '') user_id, "
                "COALESCE(page, 1) page, COALESCE(start_offset, 0) start_offset "
                f"FROM rag_chunks {where} ORDER BY id LIMIT %s OFFSET %s",
                (*params, max(1, min(limit, 100)), max(0, offset)),
            ).fetchall())

    def rag_chunk_count(self, user_id: str | None = None) -> int:
        """统计分块数量，不把正文搬进内存。"""
        where = "" if user_id is None else "WHERE user_id=%s"
        params: tuple = () if user_id is None else (str(user_id),)
        with self.connection() as connection:
            row = connection.execute(f"SELECT COUNT(*) AS count FROM rag_chunks {where}", params).fetchone()
        return int((row or {}).get("count", 0))

    def rag_owner(self, doc_hash: str) -> str:
        """查询文档所属用户，删除鉴权不依赖内存中的全量分块。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT user_id FROM rag_chunks WHERE doc_hash=%s LIMIT 1", (doc_hash,),
            ).fetchone()
        return str((row or {}).get("user_id", ""))

    def replace_rag_document(self, doc_hash: str, rows: list[dict]) -> None:
        """在同一事务中替换指定文档的全部分块。"""
        with self.connection() as connection:
            self._replace_rag_rows(connection, doc_hash, rows)

    def replace_rag_document_with_job(self, doc_hash: str, user_id: str, rows: list[dict]) -> None:
        """事实分块和索引任务同事务提交，消除 PostgreSQL 成功但 outbox 丢失的窗口。"""
        with self.connection() as connection:
            self._replace_rag_rows(connection, doc_hash, rows)
            connection.execute(
                "INSERT INTO rag_index_jobs (doc_hash, user_id, action, payload, generation) "
                "VALUES (%s,%s,'index',%s::jsonb,%s) ON CONFLICT DO NOTHING",
                (doc_hash, str(user_id), json.dumps(rows, ensure_ascii=False), uuid4().hex),
            )

    @staticmethod
    def _replace_rag_rows(connection, doc_hash: str, rows: list[dict]) -> None:
        """替换分块的 SQL，调用方负责事务边界。"""
        connection.execute("DELETE FROM rag_chunks WHERE doc_hash = %s", (doc_hash,))
        for row in rows:
            connection.execute(
                "INSERT INTO rag_chunks (doc_hash, chunk_idx, content, parent_content, document_id, version_id, section, user_id, page, start_offset) "
                "VALUES (%s,%s,%s,NULLIF(%s,''),NULLIF(%s,''),NULLIF(%s,''),NULLIF(%s,''),%s,%s,%s)",
                (doc_hash, row["chunk_idx"], row["content"], row["parent_content"],
                 row["document_id"], row["version_id"], row["section"], row.get("user_id", ""),
                 row.get("page", 1), row.get("start_offset", 0)),
            )

    def delete_rag_document(self, doc_hash: str) -> None:
        """删除指定文档摘要对应的分块。"""
        with self.connection() as connection:
            connection.execute("DELETE FROM rag_chunks WHERE doc_hash = %s", (doc_hash,))

    def delete_rag_document_with_job(self, doc_hash: str, user_id: str) -> None:
        """事实删除与索引删除同事务提交。"""
        with self.connection() as connection:
            connection.execute("DELETE FROM rag_chunks WHERE doc_hash = %s", (doc_hash,))
            connection.execute(
                "INSERT INTO rag_index_jobs (doc_hash, user_id, action, payload, generation) "
                "VALUES (%s,%s,'delete','[]'::jsonb,%s) ON CONFLICT DO NOTHING",
                (doc_hash, str(user_id), uuid4().hex),
            )

    def rag_hashes_for_document(self, document_id: str, user_id: str) -> list[str]:
        """查询同一文档历史版本的分块哈希，用于新版本入库时清理旧索引。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT DISTINCT doc_hash FROM rag_chunks WHERE document_id=%s AND user_id=%s",
                (str(document_id), str(user_id)),
            ).fetchall()
        return [str(row["doc_hash"]) for row in rows]

    def enqueue_rag_job(self, doc_hash: str, user_id: str, action: str,
                        rows: list[dict] | None = None) -> str:
        """把 ES/Milvus 写入放入 outbox，数据库成功不再等于索引成功。"""
        generation = uuid4().hex
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO rag_index_jobs (doc_hash, user_id, action, payload, generation) "
                "VALUES (%s,%s,%s,%s::jsonb,%s) ON CONFLICT DO NOTHING",
                (doc_hash, str(user_id), action, json.dumps(rows or [], ensure_ascii=False), generation),
            )
        return generation

    def claim_rag_jobs(self, batch_size: int, worker_id: str) -> list[dict]:
        """用 SKIP LOCKED 领取一批索引任务，多实例不会重复消费。"""
        with self.connection() as connection:
            # worker 崩溃后 processing 任务不会永久卡住：超时租约自动回到 pending。
            connection.execute(
                "UPDATE rag_index_jobs SET status='pending', locked_at=NULL, locked_by=NULL "
                "WHERE status='processing' AND locked_at < NOW() - INTERVAL '10 minutes'"
            )
            rows = connection.execute(
                "WITH claimed AS ("
                " SELECT id FROM rag_index_jobs WHERE status='pending' AND available_at <= NOW()"
                " ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s"
                ") UPDATE rag_index_jobs AS job SET status='processing', locked_at=NOW(), locked_by=%s "
                "FROM claimed WHERE job.id=claimed.id "
                "RETURNING job.id,job.doc_hash,job.user_id,job.action,job.payload,job.attempts",
                (batch_size, worker_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_rag_job_processed(self, job_id: int) -> None:
        """标记索引任务成功。"""
        with self.connection() as connection:
            connection.execute(
                "UPDATE rag_index_jobs SET status='processed', processed_at=NOW(), locked_at=NULL, locked_by=NULL "
                "WHERE id=%s", (job_id,),
            )

    def fail_rag_job(self, job_id: int, error: str, max_attempts: int = 10) -> None:
        """失败任务指数退避；超过上限进入 dead，供对账查询。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT attempts FROM rag_index_jobs WHERE id=%s FOR UPDATE", (job_id,),
            ).fetchone()
            attempts = int((row or {}).get("attempts", 0)) + 1
            status = "dead" if attempts >= max_attempts else "pending"
            delay = min(300, 2 ** min(attempts, 8))
            connection.execute(
                "UPDATE rag_index_jobs SET status=%s, attempts=%s, available_at=NOW()+make_interval(secs=>%s), "
                "locked_at=NULL, locked_by=NULL, last_error=%s WHERE id=%s",
                (status, attempts, delay, str(error)[:500], job_id),
            )

    def rag_job_stats(self) -> dict[str, int]:
        """返回各状态任务数，供 /readyz 和运维对账。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM rag_index_jobs GROUP BY status"
            ).fetchall()
        counts = {str(row["status"]): int(row["count"]) for row in rows}
        return {status: counts.get(status, 0) for status in ("pending", "processing", "processed", "dead")}

    # 用户记忆与投影事件
    def load_memories(self) -> list[dict]:
        """加载长期记忆及其治理状态。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,user_id,content,importance,COALESCE(embedding,'[]'::jsonb) embedding,created_at,last_accessed,"
                "category,tags,COALESCE(slot_hint,'') slot_hint,quarantined,COALESCE(quarantine_reason,'') quarantine_reason,"
                "superseded,superseded_at,supersedes,version,updated_at,deleted_at,content_hash,embedding_model,embedding_revision,source,"
                "confidence,source_trust,valid_until,last_confirmed,conflict_group "
                "FROM long_term_memory ORDER BY id"
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def load_memories_by_ids(self, user_id: str, ids: list[int]) -> list[dict]:
        """按用户和候选标识读取记忆当前状态，避免使用过期投影。"""
        if not ids:
            return []
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,user_id,content,importance,category,tags,slot_hint,quarantined,"
                "superseded,deleted_at,source,version,confidence,source_trust,valid_until,last_confirmed,conflict_group,updated_at "
                "FROM long_term_memory WHERE user_id=%s AND id=ANY(%s)",
                (str(user_id), ids),
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def load_preferences(self) -> dict[str, dict[str, str]]:
        """按用户汇总已保存的偏好。"""
        result: dict[str, dict[str, str]] = {}
        with self.connection() as connection:
            for row in connection.execute("SELECT user_id,key,value FROM user_preferences"):
                result.setdefault(str(row["user_id"]), {})[row["key"]] = row["value"]
        return result

    def save_chat(self, user_id: str, role: str, content: str) -> None:
        """追加一条用户或助手消息。"""
        with self.connection() as connection:
            connection.execute("INSERT INTO chat_history (user_id,role,content) VALUES (%s,%s,%s)", (user_id, role, content))

    def save_preference(self, user_id: str, key: str, value: str) -> None:
        """新增或更新用户偏好。"""
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO user_preferences (user_id,key,value) VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id,key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()",
                (user_id, key, value),
            )

    def create_memory(self, item: dict) -> int:
        """保存长期记忆，并为派生索引写入 outbox 事件。"""
        with self.connection() as connection:
            row = connection.execute(
                "INSERT INTO long_term_memory (user_id,content,importance,embedding,category,tags,slot_hint,"
                "supersedes,content_hash,embedding_model,embedding_revision,source,confidence,source_trust,"
                "valid_until,last_confirmed,conflict_group) "
                "VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULLIF(%s,'')::timestamptz,NULLIF(%s,'')::timestamptz,COALESCE(NULLIF(%s,''),'')) RETURNING id",
                (item["user_id"], item["content"], item["importance"], json.dumps(item["embedding"]),
                 item["category"], item["tags"], item["slot_hint"] or None, item["supersedes"],
                 item["content_hash"], item["embedding_model"], item["embedding_revision"], item.get("source", "manual"),
                 item.get("confidence", 0.6), item.get("source_trust", "user"), item.get("valid_until", ""),
                 item.get("last_confirmed", ""), item.get("conflict_group", "")),
            ).fetchone()
            memory_id = int(row["id"])
            if item["supersedes"]:
                connection.execute(
                    "UPDATE long_term_memory SET superseded=TRUE,superseded_at=NOW() WHERE id=ANY(%s)",
                    (item["supersedes"],),
                )
            payload = dict(item, id=memory_id)
            for target in ("milvus", "neo4j"):
                connection.execute(
                    "INSERT INTO memory_outbox (event_id,aggregate_id,user_id,aggregate_version,event_type,target,payload) "
                    "VALUES (%s,%s,%s,1,'memory.upserted',%s,%s::jsonb)",
                    (uuid4(), memory_id, item["user_id"], target, json.dumps(payload, ensure_ascii=False)),
                )
            return memory_id

    def set_memory_quarantine(self, user_id: str, memory_id: int, quarantined: bool, reason: str) -> None:
        """更新指定用户记忆的隔离状态。"""
        with self.connection() as connection:
            connection.execute(
                "UPDATE long_term_memory SET quarantined=%s,quarantine_reason=NULLIF(%s,''),updated_at=NOW() "
                "WHERE id=%s AND user_id=%s",
                (quarantined, reason, memory_id, user_id),
            )

    def claim_outbox(self, target: str, batch_size: int, worker_id: str) -> list[dict]:
        """加锁领取一批待投影或超时的 outbox 事件。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,target,payload,attempts FROM memory_outbox "
                "WHERE target=%s AND ((status='pending' AND available_at<=NOW()) "
                "OR (status='processing' AND locked_at<NOW()-INTERVAL '30 seconds')) "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s", (target, batch_size),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            if ids:
                connection.execute(
                    "UPDATE memory_outbox SET status='processing',locked_by=%s,locked_at=NOW() WHERE id=ANY(%s)",
                    (worker_id, ids),
                )
        return [_json_ready(dict(row)) for row in rows]

    def mark_outbox_processed(self, event_id: int) -> None:
        """把投影事件标记为已处理。"""
        with self.connection() as connection:
            connection.execute(
                "UPDATE memory_outbox SET status='processed',processed_at=NOW(),locked_by=NULL,locked_at=NULL WHERE id=%s",
                (event_id,),
            )

    def fail_outbox(self, event_id: int, error: str, max_attempts: int) -> None:
        """记录投影失败，并按重试次数安排退避或终止。"""
        with self.connection() as connection:
            connection.execute(
                "UPDATE memory_outbox SET attempts=attempts+1,last_error=%s,"
                "status=CASE WHEN attempts+1 >= %s THEN 'dead' ELSE 'pending' END,"
                "available_at=NOW()+(INTERVAL '1 second' * LEAST(300, POWER(2,attempts))),"
                "locked_by=NULL,locked_at=NULL WHERE id=%s",
                (error, max_attempts, event_id),
            )

    def update_memory(self, item: dict, event_type: str = "memory.updated") -> None:
        """写回治理字段，并在同一事务中追加投影事件。"""
        with self.connection() as connection:
            connection.execute(
                "UPDATE long_term_memory SET importance=%s,confidence=%s,superseded=%s,superseded_at=%s,"
                "deleted_at=%s,updated_at=NOW(),last_confirmed=NULLIF(%s,'')::timestamptz,"
                "valid_until=NULLIF(%s,'')::timestamptz,conflict_group=%s WHERE id=%s AND user_id=%s",
                (item["importance"], item.get("confidence", 0.6), item.get("superseded", False),
                 item.get("superseded_at"), item.get("deleted_at"), item.get("last_confirmed", ""),
                 item.get("valid_until", ""), item.get("conflict_group", ""), int(item["id"]), item["user_id"]),
            )
            if event_type in {"memory.deleted", "memory.upserted"}:
                for target in ("milvus", "neo4j"):
                    connection.execute(
                        "INSERT INTO memory_outbox (event_id,aggregate_id,user_id,aggregate_version,event_type,target,payload) "
                        "VALUES (%s,%s,%s,1,%s,%s,%s::jsonb)",
                        (uuid4(), int(item["id"]), item["user_id"], event_type, target,
                         json.dumps(item, ensure_ascii=False, default=str)),
                    )

    def outbox_stats(self) -> dict:
        """统计投影队列积压、死信和最老事件滞后时间。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT status,target,COUNT(*) AS count FROM memory_outbox GROUP BY status,target"
            ).fetchall()
            oldest = connection.execute(
                "SELECT MIN(created_at) AS oldest FROM memory_outbox WHERE status='pending'"
            ).fetchone()
        counts = [{"status": row["status"], "target": row["target"], "count": int(row["count"])} for row in rows]
        dead = sum(row["count"] for row in counts if row["status"] == "dead")
        pending = sum(row["count"] for row in counts if row["status"] == "pending")
        lag_seconds = None
        if oldest and oldest["oldest"]:
            lag_seconds = max(0, int((datetime.now(timezone.utc) - oldest["oldest"].astimezone(timezone.utc)).total_seconds()))
        return {"pending": pending, "dead": dead, "counts": counts, "oldest_pending_lag_seconds": lag_seconds}

    def list_dead_outbox(self, limit: int = 50) -> list[dict]:
        """列出死信事件，供修复接口展示。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,target,aggregate_id,attempts,last_error,created_at FROM memory_outbox "
                "WHERE status='dead' ORDER BY id DESC LIMIT %s", (int(limit),),
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def requeue_dead_outbox(self, limit: int = 50) -> int:
        """把死信事件重置为待处理，允许人工修复后重新投影。"""
        with self.connection() as connection:
            cursor = connection.execute(
                "UPDATE memory_outbox SET status='pending',attempts=0,available_at=NOW(),locked_at=NULL,locked_by=NULL "
                "WHERE id IN (SELECT id FROM memory_outbox WHERE status='dead' ORDER BY id LIMIT %s)",
                (int(limit),),
            )
            return int(cursor.rowcount or 0)

    # 用户 Skill
    def list_skills(self, user_id: str) -> list[dict]:
        """列出指定用户安装的 Skill。"""
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT skill_id,name,description,category,source,COALESCE(source_url,'') source_url,invocation,"
                "COALESCE(endpoint,'') endpoint,COALESCE(prompt_template,'') prompt_template,params parameters,enabled,installed_at "
                "FROM installed_skills WHERE user_id=%s ORDER BY installed_at", (user_id,),
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def install_skill(self, user_id: str, skill: dict) -> None:
        """幂等写入用户 Skill。"""
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO installed_skills (user_id,skill_id,name,description,category,source,source_url,invocation,endpoint,prompt_template,params,enabled) "
                "VALUES (%s,%s,%s,%s,%s,%s,NULLIF(%s,''),%s,NULLIF(%s,''),NULLIF(%s,''),%s::jsonb,%s) "
                "ON CONFLICT (user_id,skill_id) DO NOTHING",
                (user_id, skill["skill_id"], skill["name"], skill["description"], skill["category"], skill["source"],
                 skill.get("source_url", ""), skill["invocation"], skill.get("endpoint", ""), skill["prompt_template"],
                 json.dumps(skill["parameters"], ensure_ascii=False), skill["enabled"]),
            )

    def toggle_skill(self, user_id: str, skill_id: str, enabled: bool) -> bool:
        """切换用户 Skill 的启用状态。"""
        with self.connection() as connection:
            cursor = connection.execute("UPDATE installed_skills SET enabled=%s WHERE user_id=%s AND skill_id=%s", (enabled, user_id, skill_id))
            return cursor.rowcount > 0

    def uninstall_skill(self, user_id: str, skill_id: str) -> bool:
        """删除用户安装的 Skill。"""
        with self.connection() as connection:
            cursor = connection.execute("DELETE FROM installed_skills WHERE user_id=%s AND skill_id=%s", (user_id, skill_id))
            return cursor.rowcount > 0

    # 版本化文档
    def write_document(self, request: dict) -> dict:
        """创建文档或追加版本，并返回当前版本。"""
        title, content = str(request.get("title", "")).strip(), str(request.get("content_md", "")).strip()
        if not title or not content:
            raise ValueError("title and content_md are required")
        document_id = str(request.get("document_id", "")).strip()
        created = not document_id
        if created:
            document_id = _id("doc")
        with self.connection() as connection:
            if created:
                connection.execute(
                    "INSERT INTO documents (id,title,doc_type,source,status,created_by) VALUES (%s,%s,%s,%s,'active',%s)",
                    (document_id, title, request.get("doc_type") or "note", request.get("source") or "agent_generated", request.get("created_by") or "agent"),
                )
                version_number = 1
            else:
                row = connection.execute("SELECT COALESCE(MAX(version),0)+1 next_version FROM document_versions WHERE document_id=%s", (document_id,)).fetchone()
                if row is None:
                    raise KeyError(f"document not found: {document_id}")
                version_number = int(row["next_version"])
                connection.execute("UPDATE documents SET title=%s,doc_type=%s,source=%s,status='active',updated_at=NOW() WHERE id=%s",
                                   (title, request.get("doc_type") or "note", request.get("source") or "agent_generated", document_id))
            version_id = _id("ver")
            connection.execute(
                "INSERT INTO document_versions (id,document_id,version,content_md,summary,metadata) VALUES (%s,%s,%s,%s,NULLIF(%s,''),%s::jsonb)",
                (version_id, document_id, version_number, content, request.get("summary", ""), json.dumps(request.get("metadata") or {}, ensure_ascii=False)),
            )
        document, version = self.get_document(document_id)
        return {"document": document, "version": version, "created": created}

    def list_documents(self) -> list[dict]:
        """列出未删除文档及其最新版本号。"""
        with self.connection() as connection:
            rows = connection.execute(_DOCUMENT_SELECT + " WHERE d.status <> 'deleted' ORDER BY d.updated_at DESC").fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def get_document(self, document_id: str) -> tuple[dict, dict]:
        """读取文档元数据和最新版本。"""
        with self.connection() as connection:
            row = connection.execute(_DOCUMENT_SELECT + " WHERE d.id=%s", (document_id,)).fetchone()
            if row is None:
                raise KeyError(f"document not found: {document_id}")
            version = connection.execute(
                "SELECT id,document_id,version,content_md,COALESCE(summary,'') summary,COALESCE(metadata,'{}'::jsonb) metadata,created_at "
                "FROM document_versions WHERE id=%s", (row["latest_version_id"],),
            ).fetchone()
        return _json_ready(dict(row)), _json_ready(dict(version))

    def get_document_version(self, version_id: str) -> dict:
        """按版本标识读取文档内容。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT id,document_id,version,content_md,COALESCE(summary,'') summary,COALESCE(metadata,'{}'::jsonb) metadata,created_at "
                "FROM document_versions WHERE id=%s", (version_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"version not found: {version_id}")
        return _json_ready(dict(row))

    # 会话与消息：对话历史是产品状态，必须落在服务端而不是浏览器
    def create_conversation(self, user_id: str, title: str = "") -> dict:
        """新建会话并返回可直接序列化的元数据。"""
        conversation_id = uuid4().hex
        title = (title or "新对话").strip()[:80] or "新对话"
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO conversations (id,user_id,title) VALUES (%s,%s,%s)",
                (conversation_id, str(user_id), title),
            )
        return {"id": conversation_id, "title": title}

    def list_conversations(self, user_id: str, limit: int = 50, offset: int = 0) -> list[dict]:
        """列出会话，附带消息数和最后一条消息摘要，避免前端逐条拉取。"""
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT c.id, c.title, c.created_at, c.updated_at,
                          COALESCE(m.message_count, 0) AS message_count,
                          COALESCE(m.last_message, '') AS last_message
                   FROM conversations c
                   LEFT JOIN LATERAL (
                     SELECT COUNT(*) AS message_count,
                            (SELECT content FROM conversation_messages
                             WHERE conversation_id=c.id ORDER BY id DESC LIMIT 1) AS last_message
                     FROM conversation_messages WHERE conversation_id=c.id
                   ) m ON TRUE
                   WHERE c.user_id=%s ORDER BY c.updated_at DESC LIMIT %s OFFSET %s""",
                (str(user_id), max(1, min(int(limit), 200)), max(0, int(offset))),
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def get_conversation(self, user_id: str, conversation_id: str) -> dict | None:
        """按用户读取会话，跨用户访问返回 None。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT id,title,created_at,updated_at FROM conversations WHERE id=%s AND user_id=%s",
                (conversation_id, str(user_id)),
            ).fetchone()
        return _json_ready(dict(row)) if row else None

    def rename_conversation(self, user_id: str, conversation_id: str, title: str) -> bool:
        """修改标题；空标题拒绝，避免产生无法识别的会话。"""
        title = (title or "").strip()[:80]
        if not title:
            return False
        with self.connection() as connection:
            cursor = connection.execute(
                "UPDATE conversations SET title=%s, updated_at=NOW() WHERE id=%s AND user_id=%s",
                (title, conversation_id, str(user_id)),
            )
            return cursor.rowcount > 0

    def delete_conversation(self, user_id: str, conversation_id: str) -> bool:
        """删除会话及其消息；外键级联保证不留孤儿消息。"""
        with self.connection() as connection:
            cursor = connection.execute(
                "DELETE FROM conversations WHERE id=%s AND user_id=%s", (conversation_id, str(user_id)),
            )
            return cursor.rowcount > 0

    def append_conversation_message(self, conversation_id: str, user_id: str, role: str,
                                    content: str, run_id: str = "", mode: str = "",
                                    meta: dict | None = None) -> dict:
        """追加一条消息并刷新会话时间；内容为空时仍允许，避免前端丢占位。"""
        with self.connection() as connection:
            row = connection.execute(
                """INSERT INTO conversation_messages (conversation_id,user_id,role,content,run_id,mode,meta)
                   VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING id,created_at""",
                (conversation_id, str(user_id), role, str(content), run_id, mode,
                 json.dumps(meta or {}, ensure_ascii=False)),
            ).fetchone()
            connection.execute("UPDATE conversations SET updated_at=NOW() WHERE id=%s", (conversation_id,))
        return {"id": int(row["id"]) if row else 0, "created_at": _json_ready(row["created_at"]) if row else ""}

    def list_conversation_messages(self, user_id: str, conversation_id: str,
                                   limit: int = 30, before_id: int | None = None) -> list[dict]:
        """按时间正序返回最近若干条消息，支持用 before_id 向前翻页。"""
        limit = max(1, min(int(limit), 100))
        with self.connection() as connection:
            if before_id:
                rows = connection.execute(
                    """SELECT id,role,content,run_id,mode,meta,created_at FROM conversation_messages
                       WHERE conversation_id=%s AND user_id=%s AND id < %s
                       ORDER BY id DESC LIMIT %s""",
                    (conversation_id, str(user_id), int(before_id), limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT id,role,content,run_id,mode,meta,created_at FROM conversation_messages
                       WHERE conversation_id=%s AND user_id=%s ORDER BY id DESC LIMIT %s""",
                    (conversation_id, str(user_id), limit),
                ).fetchall()
        return [_json_ready(dict(row)) for row in reversed(rows)]

    def conversation_turn_count(self, user_id: str, conversation_id: str) -> int:
        """统计用户消息数，用于生成首条标题后不再覆盖。"""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM conversation_messages WHERE conversation_id=%s AND user_id=%s AND role='user'",
                (conversation_id, str(user_id)),
            ).fetchone()
        return int(row["total"]) if row else 0


_DOCUMENT_SELECT = """SELECT d.id,d.title,d.doc_type,d.source,d.status,d.created_by,d.created_at,d.updated_at,
    COALESCE(v.version,0) latest_version,COALESCE(v.id,'') latest_version_id
    FROM documents d LEFT JOIN LATERAL (
      SELECT id,version FROM document_versions WHERE document_id=d.id ORDER BY version DESC LIMIT 1
    ) v ON TRUE"""


def _json_ready(value):
    """把数据库值转换为可 JSON 序列化的结构。"""
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value
