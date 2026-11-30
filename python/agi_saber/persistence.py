"""PostgreSQL source-of-truth adapter using the existing Go schema."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from agi_saber.user_repo import build_conninfo


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


class PostgresStore:
    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo

    @classmethod
    def connect(cls, settings: dict) -> "PostgresStore | None":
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
        return psycopg.connect(self.conninfo, row_factory=dict_row)

    def bootstrap(self) -> None:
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
            """CREATE TABLE IF NOT EXISTS rag_chunks (
                id BIGSERIAL PRIMARY KEY, doc_hash TEXT NOT NULL, chunk_idx INT NOT NULL,
                content TEXT NOT NULL, embedding JSONB, created_at TIMESTAMP DEFAULT NOW(),
                parent_content TEXT, document_id TEXT, version_id TEXT, section TEXT,
                UNIQUE(doc_hash, chunk_idx))""",
            """CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, doc_type TEXT NOT NULL, source TEXT NOT NULL,
                status TEXT NOT NULL, created_by TEXT NOT NULL, created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW())""",
            """CREATE TABLE IF NOT EXISTS document_versions (
                id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                version INT NOT NULL, content_md TEXT NOT NULL, summary TEXT, metadata JSONB,
                created_at TIMESTAMP DEFAULT NOW(), UNIQUE(document_id, version))""",
            """CREATE TABLE IF NOT EXISTS installed_skills (
                user_id TEXT NOT NULL, skill_id TEXT NOT NULL, name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT 'office',
                source TEXT NOT NULL, source_url TEXT, invocation TEXT NOT NULL DEFAULT 'prompt',
                endpoint TEXT, prompt_template TEXT, params JSONB NOT NULL DEFAULT '[]',
                enabled BOOLEAN NOT NULL DEFAULT FALSE, installed_at TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (user_id, skill_id))""",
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

    # RAG
    def load_rag_chunks(self) -> list[dict]:
        with self.connection() as connection:
            return list(connection.execute(
                "SELECT doc_hash, chunk_idx, content, COALESCE(parent_content, '') parent_content, "
                "COALESCE(document_id, '') document_id, COALESCE(version_id, '') version_id, "
                "COALESCE(section, '') section FROM rag_chunks ORDER BY id"
            ).fetchall())

    def replace_rag_document(self, doc_hash: str, rows: list[dict]) -> None:
        with self.connection() as connection:
            connection.execute("DELETE FROM rag_chunks WHERE doc_hash = %s", (doc_hash,))
            for row in rows:
                connection.execute(
                    "INSERT INTO rag_chunks (doc_hash, chunk_idx, content, parent_content, document_id, version_id, section) "
                    "VALUES (%s,%s,%s,NULLIF(%s,''),NULLIF(%s,''),NULLIF(%s,''),NULLIF(%s,''))",
                    (doc_hash, row["chunk_idx"], row["content"], row["parent_content"],
                     row["document_id"], row["version_id"], row["section"]),
                )

    def delete_rag_document(self, doc_hash: str) -> None:
        with self.connection() as connection:
            connection.execute("DELETE FROM rag_chunks WHERE doc_hash = %s", (doc_hash,))

    # Memory
    def load_memories(self) -> list[dict]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT id,user_id,content,importance,COALESCE(embedding,'[]'::jsonb) embedding,created_at,last_accessed,"
                "category,tags,COALESCE(slot_hint,'') slot_hint,quarantined,COALESCE(quarantine_reason,'') quarantine_reason,"
                "superseded,superseded_at,supersedes,version,updated_at,deleted_at,content_hash,embedding_model,embedding_revision "
                "FROM long_term_memory ORDER BY id"
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def load_preferences(self) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = {}
        with self.connection() as connection:
            for row in connection.execute("SELECT user_id,key,value FROM user_preferences"):
                result.setdefault(str(row["user_id"]), {})[row["key"]] = row["value"]
        return result

    def save_chat(self, user_id: str, role: str, content: str) -> None:
        with self.connection() as connection:
            connection.execute("INSERT INTO chat_history (user_id,role,content) VALUES (%s,%s,%s)", (user_id, role, content))

    def save_preference(self, user_id: str, key: str, value: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO user_preferences (user_id,key,value) VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id,key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()",
                (user_id, key, value),
            )

    def create_memory(self, item: dict) -> int:
        with self.connection() as connection:
            row = connection.execute(
                "INSERT INTO long_term_memory (user_id,content,importance,embedding,category,tags,slot_hint,"
                "supersedes,content_hash,embedding_model,embedding_revision) "
                "VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (item["user_id"], item["content"], item["importance"], json.dumps(item["embedding"]),
                 item["category"], item["tags"], item["slot_hint"] or None, item["supersedes"],
                 item["content_hash"], item["embedding_model"], item["embedding_revision"]),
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
        with self.connection() as connection:
            connection.execute(
                "UPDATE long_term_memory SET quarantined=%s,quarantine_reason=NULLIF(%s,''),updated_at=NOW() "
                "WHERE id=%s AND user_id=%s",
                (quarantined, reason, memory_id, user_id),
            )

    def claim_outbox(self, target: str, batch_size: int, worker_id: str) -> list[dict]:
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
        with self.connection() as connection:
            connection.execute(
                "UPDATE memory_outbox SET status='processed',processed_at=NOW(),locked_by=NULL,locked_at=NULL WHERE id=%s",
                (event_id,),
            )

    def fail_outbox(self, event_id: int, error: str, max_attempts: int) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE memory_outbox SET attempts=attempts+1,last_error=%s,"
                "status=CASE WHEN attempts+1 >= %s THEN 'dead' ELSE 'pending' END,"
                "available_at=NOW()+(INTERVAL '1 second' * LEAST(300, POWER(2,attempts))),"
                "locked_by=NULL,locked_at=NULL WHERE id=%s",
                (error, max_attempts, event_id),
            )

    # Skills
    def list_skills(self, user_id: str) -> list[dict]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT skill_id,name,description,category,source,COALESCE(source_url,'') source_url,invocation,"
                "COALESCE(endpoint,'') endpoint,COALESCE(prompt_template,'') prompt_template,params parameters,enabled,installed_at "
                "FROM installed_skills WHERE user_id=%s ORDER BY installed_at", (user_id,),
            ).fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def install_skill(self, user_id: str, skill: dict) -> None:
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
        with self.connection() as connection:
            cursor = connection.execute("UPDATE installed_skills SET enabled=%s WHERE user_id=%s AND skill_id=%s", (enabled, user_id, skill_id))
            return cursor.rowcount > 0

    def uninstall_skill(self, user_id: str, skill_id: str) -> bool:
        with self.connection() as connection:
            cursor = connection.execute("DELETE FROM installed_skills WHERE user_id=%s AND skill_id=%s", (user_id, skill_id))
            return cursor.rowcount > 0

    # Documents
    def write_document(self, request: dict) -> dict:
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
        with self.connection() as connection:
            rows = connection.execute(_DOCUMENT_SELECT + " WHERE d.status <> 'deleted' ORDER BY d.updated_at DESC").fetchall()
        return [_json_ready(dict(row)) for row in rows]

    def get_document(self, document_id: str) -> tuple[dict, dict]:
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
        with self.connection() as connection:
            row = connection.execute(
                "SELECT id,document_id,version,content_md,COALESCE(summary,'') summary,COALESCE(metadata,'{}'::jsonb) metadata,created_at "
                "FROM document_versions WHERE id=%s", (version_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"version not found: {version_id}")
        return _json_ready(dict(row))


_DOCUMENT_SELECT = """SELECT d.id,d.title,d.doc_type,d.source,d.status,d.created_by,d.created_at,d.updated_at,
    COALESCE(v.version,0) latest_version,COALESCE(v.id,'') latest_version_id
    FROM documents d LEFT JOIN LATERAL (
      SELECT id,version FROM document_versions WHERE document_id=d.id ORDER BY version DESC LIMIT 1
    ) v ON TRUE"""


def _json_ready(value):
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value
