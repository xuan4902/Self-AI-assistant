"""User-scoped short, long-term and preference memory."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from threading import RLock


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class MemoryService:
    def __init__(self, short_term_max_turns: int = 5, store=None) -> None:
        self.short_term_max_turns = max(1, short_term_max_turns)
        self._short: dict[str, deque] = defaultdict(lambda: deque(maxlen=self.short_term_max_turns))
        self._preferences: dict[str, dict[str, str]] = defaultdict(dict)
        self._long: list[dict] = []
        self._outbox: list[dict] = []
        self._next_id = 1
        self._lock = RLock()
        self.store = store
        if self.store:
            self._long = [dict(item) for item in self.store.load_memories()]
            if self._long:
                self._next_id = max(int(item["id"]) for item in self._long) + 1
            for user_id, values in self.store.load_preferences().items():
                self._preferences[str(user_id)].update(values)

    def add_message(self, user_id: str, role: str, content: str) -> None:
        self._short[str(user_id)].append({"role": role, "content": content, "created_at": _now()})
        if self.store:
            self.store.save_chat(str(user_id), role, content)
        self.extract_preference(str(user_id), content)

    def save_preference(self, user_id: str, key: str, value: str) -> None:
        if key.strip() and value.strip():
            self._preferences[str(user_id)][key.strip()] = value.strip()
            if self.store:
                self.store.save_preference(str(user_id), key.strip(), value.strip())

    def extract_preference(self, user_id: str, message: str) -> tuple[str, str] | None:
        patterns = [
            (r"我喜欢(.+)", "like"), (r"我偏好(.+)", "preference"),
            (r"请用(.+?)(?:回答|回复)", "response_style"),
        ]
        for pattern, key in patterns:
            match = re.search(pattern, message)
            if match:
                value = match.group(1).strip(" ，。,.!")
                if value:
                    self.save_preference(user_id, key, value)
                    return key, value
        return None

    def store_long_term(
        self,
        user_id: str,
        content: str,
        importance: float = 0.5,
        category: str = "general",
        tags: list[str] | None = None,
        slot_hint: str = "",
        supersedes: list[int] | None = None,
    ) -> dict:
        with self._lock:
            item = {
                "id": self._next_id, "user_id": str(user_id), "content": content,
                "importance": max(0.0, min(1.0, importance)), "embedding": [],
                "created_at": _now(), "last_accessed": _now(), "updated_at": _now(),
                "category": category or "general", "tags": tags or [], "slot_hint": slot_hint,
                "quarantined": False, "quarantine_reason": "", "superseded": False,
                "superseded_at": None, "supersedes": supersedes or [], "version": 1,
                "deleted_at": None,
                "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "embedding_model": "", "embedding_revision": "",
            }
            if self.store:
                item["id"] = int(self.store.create_memory(item))
            self._next_id = max(self._next_id + 1, int(item["id"]) + 1)
            for old_id in item["supersedes"]:
                old = self._find(old_id)
                if old:
                    old["superseded"] = True
                    old["superseded_at"] = _now()
            self._long.append(item)
            for target in ("milvus", "neo4j"):
                self._outbox.append({
                    "id": len(self._outbox) + 1, "aggregate_id": item["id"],
                    "aggregate_version": item["version"], "event_type": "memory.upserted",
                    "target": target, "payload": dict(item), "status": "pending",
                    "attempts": 0, "created_at": _now(),
                })
            return dict(item)

    def recall(self, user_id: str, query: str, top_k: int = 3) -> list[dict]:
        terms = set(re.findall(r"[\w\u4e00-\u9fff]", query.lower()))
        candidates = []
        for item in self._long:
            if item["user_id"] != str(user_id) or item["quarantined"] or item["superseded"] or item["deleted_at"]:
                continue
            content_terms = set(re.findall(r"[\w\u4e00-\u9fff]", item["content"].lower()))
            score = len(terms & content_terms) + float(item["importance"])
            if score > float(item["importance"]):
                candidates.append((score, item))
        candidates.sort(key=lambda value: (value[0], value[1]["id"]), reverse=True)
        result = []
        for _, item in candidates[:top_k]:
            item["last_accessed"] = _now()
            result.append(dict(item))
        return result

    def state(self, user_id: str) -> dict:
        return {
            "long_term": [dict(item) for item in self._long if item["user_id"] == str(user_id)],
            "short_term": list(self._short[str(user_id)]),
            "preference": dict(self._preferences[str(user_id)]),
        }

    def quarantine(self, user_id: str, memory_id: int, reason: str = "manual") -> bool:
        item = self._find(memory_id, user_id)
        if not item:
            return False
        item["quarantined"] = True
        item["quarantine_reason"] = reason or "manual"
        if self.store:
            self.store.set_memory_quarantine(str(user_id), memory_id, True, item["quarantine_reason"])
        return True

    def unquarantine(self, user_id: str, memory_id: int) -> bool:
        item = self._find(memory_id, user_id)
        if not item:
            return False
        item["quarantined"] = False
        item["quarantine_reason"] = ""
        if self.store:
            self.store.set_memory_quarantine(str(user_id), memory_id, False, "")
        return True

    def quarantined(self, user_id: str) -> list[dict]:
        return [dict(item) for item in self._long if item["user_id"] == str(user_id) and item["quarantined"]]

    def superseded(self, user_id: str) -> list[dict]:
        return [dict(item) for item in self._long if item["user_id"] == str(user_id) and item["superseded"]]

    def pending_events(self) -> list[dict]:
        return [dict(event) for event in self._outbox if event["status"] == "pending"]

    def mark_event_processed(self, event_id: int) -> None:
        for event in self._outbox:
            if event["id"] == event_id:
                event["status"] = "processed"
                event["processed_at"] = _now()
                return

    def _find(self, memory_id: int, user_id: str | None = None) -> dict | None:
        return next((
            item for item in self._long
            if item["id"] == memory_id and (user_id is None or item["user_id"] == str(user_id))
        ), None)
