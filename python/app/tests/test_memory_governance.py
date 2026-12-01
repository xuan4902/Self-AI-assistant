from app.services.memory_service import MemoryService
from app.services.projection_service import MilvusProjector


def test_duplicate_memory_keeps_one_fact_and_one_pair_of_projection_events():
    memory = MemoryService()
    first = memory.store_long_term("u1", "我偏好中文回答", source="chat:run-1")
    second = memory.store_long_term("u1", "我偏好中文回答", source="chat:run-2")
    other = memory.store_long_term("u2", "我偏好中文回答", source="chat:run-3")

    assert first["id"] == second["id"]
    assert first["source"] == "chat:run-1"
    assert other["id"] != first["id"]
    assert len(memory.pending_events()) == 4


def test_recall_rechecks_authoritative_memory_state_before_returning():
    item = {"id": 7, "user_id": "alice", "content": "喜欢中文回答", "importance": 0.7,
            "quarantined": False, "superseded": False, "deleted_at": None, "last_accessed": "",
            "content_hash": "hash"}

    class Store:
        def load_memories(self):
            return [dict(item)]

        def load_preferences(self):
            return {}

        def load_memories_by_ids(self, user_id, ids):
            return [{**item, "quarantined": True}]

    memory = MemoryService(store=Store())
    assert memory.recall("alice", "中文回答") == []


def test_vector_candidate_is_checked_against_database_before_recall():
    item = {"id": 8, "user_id": "alice", "content": "偏好简洁回答", "importance": 0.8,
            "quarantined": False, "superseded": False, "deleted_at": None, "source": "manual"}

    class Store:
        def load_memories(self):
            return []

        def load_preferences(self):
            return {}

        def load_memories_by_ids(self, user_id, ids):
            return [dict(item)] if user_id == "alice" and ids == [8] else []

    class Vector:
        def search(self, user_id, query, top_k):
            return [8]

    memory = MemoryService(store=Store(), vector_index=Vector())
    assert [entry["id"] for entry in memory.recall("alice", "简短点")] == [8]
    assert memory.recall("bob", "简短点") == []


def test_milvus_memory_search_filters_by_user():
    class Client:
        def __init__(self):
            self.filter = ""

        def search(self, **kwargs):
            self.filter = kwargs["filter"]
            return [[{"id": 8, "entity": {"memory_id": 8}}]]

    class Embedder:
        def embed(self, text):
            return [0.1, 0.2]

    index = MilvusProjector.__new__(MilvusProjector)
    index.client = Client()
    index.embedder = Embedder()
    index.dimension = 2

    assert index.search("alice", "简短点", 3) == [8]
    assert index.client.filter == 'user_id == "alice"'
