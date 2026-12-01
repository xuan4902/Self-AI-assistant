from app.services.memory_service import MemoryService
from app.crud.store import PostgresStore
from app.services.rag_service import RAGEngine
from app.services.skill_service import SkillService


class FakeStore:
    def __init__(self):
        self.rag_rows = []
        self.memories = []
        self.preferences = {}
        self.skills = {}
        self.calls = []

    def load_rag_chunks(self):
        return list(self.rag_rows)

    def replace_rag_document(self, doc_hash, rows):
        self.calls.append(("rag", doc_hash, rows))

    def delete_rag_document(self, doc_hash):
        self.calls.append(("delete_rag", doc_hash))

    def load_memories(self):
        return list(self.memories)

    def load_preferences(self):
        return dict(self.preferences)

    def create_memory(self, item):
        self.calls.append(("memory", item))
        return 42

    def save_preference(self, user_id, key, value):
        self.calls.append(("preference", user_id, key, value))

    def save_chat(self, user_id, role, content):
        self.calls.append(("chat", user_id, role, content))

    def set_memory_quarantine(self, user_id, memory_id, quarantined, reason):
        self.calls.append(("quarantine", user_id, memory_id, quarantined, reason))

    def list_skills(self, user_id):
        return list(self.skills.get(user_id, {}).values())

    def install_skill(self, user_id, skill):
        self.calls.append(("install_skill", user_id, skill["skill_id"]))

    def toggle_skill(self, user_id, skill_id, enabled):
        self.calls.append(("toggle_skill", user_id, skill_id, enabled))
        return True

    def uninstall_skill(self, user_id, skill_id):
        self.calls.append(("uninstall_skill", user_id, skill_id))
        return True


class RecordingConnection:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params=None):
        self.calls.append((" ".join(query.split()), params))
        return self

    def fetchone(self):
        return {"id": 7}

    def fetchall(self):
        return []


def test_rag_persists_ingest_and_delete():
    store = FakeStore()
    rag = RAGEngine(chunk_size=24, chunk_overlap=4, store=store)
    result = rag.ingest("FastAPI 持久化测试内容")
    rag.delete(result.doc_hash)
    assert store.calls[0][0] == "rag"
    assert store.calls[-1] == ("delete_rag", result.doc_hash)


def test_memory_persists_chat_preferences_and_long_term():
    store = FakeStore()
    memory = MemoryService(store=store)
    memory.add_message("1", "user", "我喜欢简洁回答")
    item = memory.store_long_term("1", "持久记忆")
    memory.quarantine("1", item["id"], "manual")
    assert item["id"] == 42
    assert any(call[0] == "chat" for call in store.calls)
    assert any(call[0] == "preference" for call in store.calls)
    assert any(call[0] == "memory" for call in store.calls)
    assert any(call[0] == "quarantine" for call in store.calls)


def test_skills_delegate_mutations_to_store():
    store = FakeStore()
    skills = SkillService(store=store)
    skill_id = skills.marketplace()["featured"][0]["id"]
    skills.install("1", skill_id)
    skills.toggle("1", skill_id, True)
    skills.uninstall("1", skill_id)
    assert [call[0] for call in store.calls] == ["install_skill", "toggle_skill", "uninstall_skill"]


def test_postgres_outbox_sql_matches_existing_go_schema(monkeypatch):
    connection = RecordingConnection()
    store = PostgresStore("unused")
    monkeypatch.setattr(store, "connection", lambda: connection)

    store.bootstrap()
    outbox_ddl = next(query for query, _ in connection.calls if "CREATE TABLE IF NOT EXISTS memory_outbox" in query)
    assert "event_id UUID NOT NULL UNIQUE" in outbox_ddl
    assert "user_id TEXT NOT NULL" in outbox_ddl
    assert "available_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in outbox_ddl
    assert "next_attempt_at" not in outbox_ddl

    connection.calls.clear()
    store.create_memory({
        "user_id": "alice", "content": "memory", "importance": 0.5, "embedding": [],
        "category": "general", "tags": [], "slot_hint": "", "supersedes": [],
        "content_hash": "hash", "embedding_model": "", "embedding_revision": "",
    })
    outbox_inserts = [call for call in connection.calls if "INSERT INTO memory_outbox" in call[0]]
    assert len(outbox_inserts) == 2
    assert all("event_id" in query and "user_id" in query for query, _ in outbox_inserts)

    connection.calls.clear()
    store.claim_outbox("milvus", 10, "worker")
    assert "available_at<=NOW()" in connection.calls[0][0]
    assert "next_attempt_at" not in connection.calls[0][0]


def test_bootstrap_backfills_known_document_owners(monkeypatch):
    connection = RecordingConnection()
    store = PostgresStore("unused")
    monkeypatch.setattr(store, "connection", lambda: connection)

    store.bootstrap()

    assert any("UPDATE rag_chunks" in query and "created_by" in query for query, _ in connection.calls)
