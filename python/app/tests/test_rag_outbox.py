import asyncio

from app.services.rag_index_worker import RAGIndexWorker


class Store:
    def __init__(self):
        self.jobs = [{"id": 1, "doc_hash": "d1", "user_id": "u", "action": "index",
                      "payload": [{"chunk_idx": 0, "content": "x"}]},
                     {"id": 2, "doc_hash": "old", "user_id": "u", "action": "delete", "payload": []}]
        self.processed = []
        self.failed = []

    def claim_rag_jobs(self, batch, worker):
        return self.jobs

    def mark_rag_job_processed(self, job_id):
        self.processed.append(job_id)

    def fail_rag_job(self, job_id, error, max_attempts):
        self.failed.append((job_id, error, max_attempts))


class Hybrid:
    def __init__(self):
        self.indexed = []
        self.deleted = []

    def index(self, doc_hash, rows):
        self.indexed.append((doc_hash, rows))

    def delete(self, doc_hash):
        self.deleted.append(doc_hash)


def test_rag_outbox_worker_indexes_and_deletes():
    store, hybrid = Store(), Hybrid()
    worker = RAGIndexWorker(store, hybrid)
    assert asyncio.run(worker.run_once()) == 2
    assert store.processed == [1, 2]
    assert hybrid.indexed[0][0] == "d1"
    assert hybrid.deleted == ["old"]


def test_rag_outbox_worker_records_failure_for_retry():
    class Broken(Hybrid):
        def index(self, doc_hash, rows):
            raise RuntimeError("milvus down")

    store = Store()
    worker = RAGIndexWorker(store, Broken())
    assert asyncio.run(worker.run_once()) == 1
    assert store.failed and store.failed[0][0] == 1
    assert store.processed == [2]
