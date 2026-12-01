from datetime import datetime, timedelta, timezone

from app.crud.runs import MemoryRunRepository


def test_run_repository_records_owner_and_terminal_state():
    runs = MemoryRunRepository()
    runs.create("run-1", "alice")
    assert runs.get("run-1", "bob") is None
    assert runs.get("run-1", "alice")["status"] == "running"

    runs.finish("run-1", "alice", "completed")
    assert runs.get("run-1", "alice")["status"] == "completed"


def test_stale_running_record_becomes_timed_out():
    runs = MemoryRunRepository()
    runs.create("run-2", "alice")
    now = datetime.now(timezone.utc)
    runs._items["run-2"]["updated_at"] = (now - timedelta(minutes=10)).isoformat()

    runs.reap_stale(stale_after_seconds=300, now=now)

    assert runs.get("run-2", "alice")["status"] == "timed_out"
    assert runs.finish("run-2", "alice", "completed") is False
