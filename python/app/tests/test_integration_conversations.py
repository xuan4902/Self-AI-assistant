"""PostgreSQL 会话与记忆仓储集成测试：覆盖新表、分页和 NOT NULL 回归。"""

import os

import pytest

pytestmark = pytest.mark.skipif(os.getenv("RUN_INTEGRATION") != "1", reason="需要 Docker，设置 RUN_INTEGRATION=1 运行")


@pytest.fixture()
def store():
    """每个测试独立启动一个 PostgreSQL 容器，避免跨测试串数据。"""
    from testcontainers.community.postgres import PostgresContainer

    from app.crud.store import PostgresStore

    with PostgresContainer("postgres:16-alpine") as postgres:
        instance = PostgresStore(postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql://"))
        instance.bootstrap()
        yield instance


def test_conversation_lifecycle_and_pagination(store):
    """会话可创建、改名、翻页读取消息，删除时级联清理。"""
    conversation = store.create_conversation("u1", "新对话")
    assert store.get_conversation("u1", conversation["id"])["title"] == "新对话"
    assert store.get_conversation("u2", conversation["id"]) is None

    for index in range(5):
        store.append_conversation_message(conversation["id"], "u1", "user" if index % 2 == 0 else "assistant", f"m{index}")
    rows = store.list_conversation_messages("u1", conversation["id"], limit=3)
    assert [row["content"] for row in rows] == ["m2", "m3", "m4"]

    older = store.list_conversation_messages("u1", conversation["id"], limit=3, before_id=rows[0]["id"])
    assert [row["content"] for row in older] == ["m0", "m1"]

    assert store.conversation_turn_count("u1", conversation["id"]) == 3
    assert store.rename_conversation("u1", conversation["id"], "改名")
    listed = store.list_conversations("u1")[0]
    assert listed["title"] == "改名" and listed["message_count"] == 5 and listed["last_message"] == "m4"

    assert store.delete_conversation("u1", conversation["id"]) is True
    assert store.get_conversation("u1", conversation["id"]) is None
    assert store.list_conversation_messages("u1", conversation["id"]) == []


def test_memory_without_conflict_group_persists(store):
    """空 conflict_group 不能再触发 NOT NULL，保证普通事实可落库。"""
    from app.services.conversation_service import ConversationService
    from app.services.memory_service import MemoryService

    memory = MemoryService(store=store)
    saved = memory.store_long_term("u1", "identity: 张思轩", 0.55, "fact", tags=["identity"], slot_hint="identity")
    assert saved["conflict_group"] == ""
    rows = store.load_memories_by_ids("u1", [saved["id"]])
    assert rows and rows[0]["content"] == "identity: 张思轩"

    conversation = ConversationService(store)
    created = conversation.create("u1")
    conversation.append("u1", created["id"], "user", "我叫张思轩")
    conversation.autotitle("u1", created["id"], "我叫张思轩")
    assert conversation.get("u1", created["id"])["title"] == "我叫张思轩"


def test_memory_conflict_resolution(store):
    """同组冲突保留指定记录，其余标记替代。"""
    from app.services.memory_service import MemoryService

    memory = MemoryService(store=store)
    first = memory.store_long_term("u1", "location: 青岛", 0.5, "fact", slot_hint="location")
    second = memory.store_long_term("u1", "location: 济南", 0.5, "fact", slot_hint="location")
    # 二次写入的近似内容会被自动替代；把两条都恢复为生效状态，模拟导入的历史冲突。
    first["superseded"] = False
    store.update_memory(first)
    second["conflict_group"] = first["conflict_group"] or "g:manual"
    first["conflict_group"] = second["conflict_group"]
    store.update_memory(first)
    store.update_memory(second)

    result = memory.resolve_conflict("u1", int(second["id"]), [int(first["id"])], "manual")
    assert result["ok"] and result["keep"] == int(second["id"])
    remaining = {row["id"]: row for row in store.load_memories_by_ids("u1", [int(first["id"]), int(second["id"])])}
    assert remaining[int(first["id"])]["superseded"] is True
    assert remaining[int(second["id"])]["superseded"] is False
