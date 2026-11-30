import asyncio
import sys
from types import SimpleNamespace

from app.services.projection_service import MilvusProjector, ProjectionWorker


class Store:
    def __init__(self):
        self.events = [{"id": 1, "target": "milvus", "payload": {"id": 7, "content": "记忆"}}]
        self.processed = []
        self.failed = []

    def claim_outbox(self, target, batch_size, worker_id):
        return [event for event in self.events if event["target"] == target][:batch_size]

    def mark_outbox_processed(self, event_id):
        self.processed.append(event_id)

    def fail_outbox(self, event_id, error, max_attempts):
        self.failed.append((event_id, error, max_attempts))


class Projector:
    def __init__(self, fail=False):
        self.payloads = []
        self.fail = fail

    async def apply(self, payload):
        if self.fail:
            raise RuntimeError("projection offline")
        self.payloads.append(payload)


def test_projection_worker_processes_claimed_event():
    store, projector = Store(), Projector()
    count = asyncio.run(ProjectionWorker(store, "milvus", projector).run_once())
    assert count == 1
    assert projector.payloads[0]["id"] == 7
    assert store.processed == [1]


def test_projection_worker_records_failure_for_retry():
    store = Store()
    count = asyncio.run(ProjectionWorker(store, "milvus", Projector(fail=True), max_attempts=5).run_once())
    assert count == 0
    assert store.failed == [(1, "projection offline", 5)]


def test_milvus_projector_reuses_go_collection_name(monkeypatch):
    calls = []

    class Client:
        def __init__(self, uri):
            calls.append(("connect", uri))

        def has_collection(self, name):
            calls.append(("has", name))
            return True

    monkeypatch.setitem(sys.modules, "pymilvus", SimpleNamespace(MilvusClient=Client))

    MilvusProjector("http://milvus:19530", 2048)

    assert ("has", "long_term_memory_vectors") in calls


def test_milvus_projector_embeds_and_writes_go_fields(monkeypatch):
    upserts = []

    class Client:
        def __init__(self, uri):
            pass

        def has_collection(self, name):
            return True

        def upsert(self, collection_name, data):
            upserts.append((collection_name, data))

    class Embedder:
        def embed(self, text):
            assert text == "remember this"
            return [0.1, 0.2]

    monkeypatch.setitem(sys.modules, "pymilvus", SimpleNamespace(MilvusClient=Client))
    projector = MilvusProjector("http://milvus:19530", 2, Embedder())

    asyncio.run(projector.apply({
        "id": 7, "user_id": "alice", "content": "remember this",
        "version": 3, "content_hash": "abc", "embedding": [],
    }))

    assert upserts == [("long_term_memory_vectors", [{
        "memory_id": 7, "embedding": [0.1, 0.2], "user_id": "alice",
        "version": 3, "content_hash": "abc",
    }])]
