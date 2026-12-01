import os

import pytest

pytestmark = pytest.mark.skipif(os.getenv("RUN_INTEGRATION") != "1", reason="需要 Docker，设置 RUN_INTEGRATION=1 运行")


def test_rag_chunks_and_outbox_commit_together():
    from testcontainers.community.postgres import PostgresContainer

    from app.crud.store import PostgresStore

    with PostgresContainer("postgres:16-alpine") as postgres:
        store = PostgresStore(postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql://"))
        store.bootstrap()
        rows = [{"chunk_idx": 0, "content": "alpha", "parent_content": "alpha",
                 "document_id": "doc", "version_id": "v1", "section": "s", "user_id": "u1",
                 "page": 2, "start_offset": 10}]
        store.replace_rag_document_with_job("hash-a", "u1", rows)
        jobs = store.claim_rag_jobs(10, "worker-a")
        assert len(jobs) == 1 and jobs[0]["action"] == "index"
        assert jobs[0]["payload"][0]["page"] == 2
        store.mark_rag_job_processed(jobs[0]["id"])
        assert store.rag_job_stats()["pending"] == 0

        store.delete_rag_document_with_job("hash-a", "u1")
        job = store.claim_rag_jobs(10, "worker-a")[0]
        assert job["action"] == "delete"
        assert store.list_rag_chunks("u1", limit=10, offset=0) == []

        from app.crud.runs import PostgresRunRepository
        runs = PostgresRunRepository(store)
        runs.create("run-1", "u1")
        runs.record_event("run-1", "token", {"text": "a"})
        runs.record_event("run-1", "token", {"text": "b"})
        assert [item["seq"] for item in runs.get_events("run-1", "u1")] == [1, 2]
