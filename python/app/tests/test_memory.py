from app.services.memory_service import MemoryService


def test_memory_is_user_scoped_and_extracts_preferences():
    memory = MemoryService(short_term_max_turns=2)
    memory.add_message("1", "user", "我喜欢简洁回答")
    memory.add_message("1", "assistant", "好的")
    memory.add_message("1", "user", "第三条")
    memory.add_message("2", "user", "其他用户")
    memory.save_preference("1", "style", "简洁")

    state = memory.state("1")
    assert len(state["short_term"]) == 2
    assert all(item["content"] != "其他用户" for item in state["short_term"])
    assert state["preference"]["style"] == "简洁"
    assert state["preference"]["like"] == "简洁回答"


def test_long_term_recall_quarantine_and_supersede():
    memory = MemoryService()
    old = memory.store_long_term("1", "用户居住在北京", category="profile")
    new = memory.store_long_term("1", "用户居住在上海", category="profile", supersedes=[old["id"]])

    assert memory.superseded("1")[0]["id"] == old["id"]
    assert memory.recall("1", "居住 上海", 3)[0]["id"] == new["id"]
    assert memory.quarantine("1", new["id"], "manual") is True
    assert memory.quarantined("1")[0]["quarantine_reason"] == "manual"
    assert memory.recall("1", "上海", 3) == []
    assert memory.unquarantine("1", new["id"]) is True


def test_memory_writes_projection_outbox_events():
    memory = MemoryService()
    item = memory.store_long_term("1", "需要投影的记忆")
    events = memory.pending_events()
    assert {event["target"] for event in events} == {"milvus", "neo4j"}
    assert all(event["aggregate_id"] == item["id"] for event in events)


def test_memory_governance_is_user_scoped():
    memory = MemoryService()
    alice = memory.store_long_term("alice", "Alice private memory")
    bob = memory.store_long_term("bob", "Bob private memory")

    assert memory.quarantine("alice", bob["id"], "not owner") is False
    assert memory.quarantine("alice", alice["id"], "manual") is True
    assert [item["id"] for item in memory.quarantined("alice")] == [alice["id"]]
    assert memory.quarantined("bob") == []
    assert memory.unquarantine("bob", alice["id"]) is False
    assert memory.unquarantine("alice", alice["id"]) is True
