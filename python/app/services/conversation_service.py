"""会话服务：服务端保存对话历史，PostgreSQL 可用时持久化，否则退回进程内。"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


def _now() -> str:
    """返回 UTC ISO 时间，前端可直接渲染。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ConversationService:
    """统一的会话读写接口，屏蔽仓储实现差异。"""

    def __init__(self, store=None) -> None:
        """绑定可选仓储；没有 PostgreSQL 时用进程内字典保持功能可用。"""
        self.store = store
        self._memory: dict[str, dict] = {}

    def create(self, user_id: str, title: str = "") -> dict:
        """新建会话。"""
        if self.store:
            return self.store.create_conversation(str(user_id), title)
        conversation_id = secrets.token_hex(16)
        title = (title or "新对话").strip()[:80] or "新对话"
        self._memory[conversation_id] = {
            "id": conversation_id, "user_id": str(user_id), "title": title,
            "created_at": _now(), "updated_at": _now(), "messages": [],
        }
        return {"id": conversation_id, "title": title}

    def list_all(self, user_id: str, limit: int = 50, offset: int = 0) -> list[dict]:
        """列出会话及摘要。"""
        if self.store:
            return self.store.list_conversations(str(user_id), limit, offset)
        rows = []
        for item in self._memory.values():
            if item["user_id"] != str(user_id):
                continue
            messages = item["messages"]
            rows.append({
                "id": item["id"], "title": item["title"], "created_at": item["created_at"],
                "updated_at": item["updated_at"], "message_count": len(messages),
                "last_message": messages[-1]["content"] if messages else "",
            })
        return sorted(rows, key=lambda row: row["updated_at"], reverse=True)[: int(limit)]

    def get(self, user_id: str, conversation_id: str) -> dict | None:
        """读取单个会话，越权返回 None。"""
        if self.store:
            return self.store.get_conversation(str(user_id), conversation_id)
        item = self._memory.get(conversation_id)
        if not item or item["user_id"] != str(user_id):
            return None
        return {key: item[key] for key in ("id", "title", "created_at", "updated_at")}

    def rename(self, user_id: str, conversation_id: str, title: str) -> bool:
        """修改会话标题。"""
        if self.store:
            return self.store.rename_conversation(str(user_id), conversation_id, title)
        item = self._memory.get(conversation_id)
        if not item or item["user_id"] != str(user_id) or not title.strip():
            return False
        item["title"] = title.strip()[:80]
        item["updated_at"] = _now()
        return True

    def delete(self, user_id: str, conversation_id: str) -> bool:
        """删除会话及其消息。"""
        if self.store:
            return self.store.delete_conversation(str(user_id), conversation_id)
        item = self._memory.get(conversation_id)
        if not item or item["user_id"] != str(user_id):
            return False
        self._memory.pop(conversation_id, None)
        return True

    def messages(self, user_id: str, conversation_id: str, limit: int = 30,
                 before_id: int | None = None) -> list[dict]:
        """按时间正序返回消息。"""
        if self.store:
            return self.store.list_conversation_messages(str(user_id), conversation_id, limit, before_id)
        item = self._memory.get(conversation_id)
        if not item or item["user_id"] != str(user_id):
            return []
        rows = item["messages"]
        if before_id:
            rows = [row for row in rows if row["id"] < int(before_id)]
        return rows[-int(limit):]

    def append(self, user_id: str, conversation_id: str, role: str, content: str,
               run_id: str = "", mode: str = "", meta: dict | None = None) -> dict:
        """追加消息；会话不存在时返回空结果而不是创建孤儿会话。"""
        if self.store:
            if not self.store.get_conversation(str(user_id), conversation_id):
                return {}
            return self.store.append_conversation_message(
                conversation_id, str(user_id), role, content, run_id, mode, meta,
            )
        item = self._memory.get(conversation_id)
        if not item or item["user_id"] != str(user_id):
            return {}
        message = {
            "id": (item["messages"][-1]["id"] + 1) if item["messages"] else 1,
            "role": role, "content": str(content), "run_id": run_id, "mode": mode,
            "meta": meta or {}, "created_at": _now(),
        }
        item["messages"].append(message)
        item["updated_at"] = message["created_at"]
        return {"id": message["id"], "created_at": message["created_at"]}

    def autotitle(self, user_id: str, conversation_id: str, content: str) -> None:
        """首条用户消息生成标题；已有自定义标题不覆盖。"""
        title = content.strip().replace("\n", " ")[:24]
        if not title:
            return
        if self.store:
            conversation = self.store.get_conversation(str(user_id), conversation_id)
            if not conversation or conversation.get("title") not in ("", "新对话"):
                return
            if self.store.conversation_turn_count(str(user_id), conversation_id) != 1:
                return
            self.store.rename_conversation(str(user_id), conversation_id, title)
            return
        item = self._memory.get(conversation_id)
        if not item:
            return
        if item["title"] in ("", "新对话") and len([row for row in item["messages"] if row["role"] == "user"]) == 1:
            item["title"] = title
            item["updated_at"] = _now()
