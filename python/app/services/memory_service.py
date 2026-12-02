"""用户记忆：短期对话、偏好和长期记忆的隔离、治理与召回。"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from threading import RLock

logger = logging.getLogger(__name__)

# 常见的提示注入与“越权改写系统设定”表达，命中后写入隔离区而不是进入召回。
_INJECTION_PATTERNS = (
    re.compile(r"忽略(之前|以上|前面).{0,12}(指令|要求|设定)"),
    re.compile(r"ignore\s+(all\s+)?(previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"(system\s*prompt|系统提示词|开发者模式|越狱)"),
    re.compile(r"(泄露|输出).{0,8}(密钥|提示词|token|api[_ ]?key)", re.IGNORECASE),
)


def _now() -> str:
    """返回 UTC 格式的当前时间。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize(text: str) -> str:
    """去掉标点与空白，仅保留用于相似度比较的内容。"""
    return re.sub(r"[\s\W_]+", "", str(text).lower())


def _text_similarity(left: str, right: str) -> float:
    """用双字词 Dice 系数估算两条记忆的语义接近程度。"""
    left, right = _normalize(left), _normalize(right)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    bigrams_left = {left[index:index + 2] for index in range(max(1, len(left) - 1))}
    bigrams_right = {right[index:index + 2] for index in range(max(1, len(right) - 1))}
    common = len(bigrams_left & bigrams_right)
    return 2 * common / max(1, len(bigrams_left) + len(bigrams_right))


def _estimate_tokens(text: str) -> int:
    """粗略估算中英文混合文本的 token 数，用于上下文预算。"""
    chinese = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z0-9_]+", text))
    return max(1, chinese + latin * 2)


class MemoryService:
    """维护记忆状态，并将长期记忆变更写入持久化层和投影队列。"""

    def __init__(self, short_term_max_turns: int = 5, store=None, vector_index=None,
                 config: dict | None = None) -> None:
        """初始化用户记忆，并从持久化层恢复长期状态。"""
        self.short_term_max_turns = max(1, short_term_max_turns)
        config = config or {}
        # 短期记忆使用定长队列，避免会话持续增长挤占提示词上下文。
        self._short: dict[str, deque] = defaultdict(lambda: deque(maxlen=self.short_term_max_turns))
        self._preferences: dict[str, dict[str, str]] = defaultdict(dict)
        self._long: list[dict] = []
        self._outbox: list[dict] = []
        self._next_id = 1
        self._lock = RLock()
        self.store = store
        self.vector_index = vector_index
        self.merge_threshold = float(config.get("similarity_threshold", 0.80))
        self.dedup_threshold = float(config.get("dedup_threshold", 0.95))
        self.ttl_days = int(config.get("ttl_days", 30))
        self.decay_rate = float(config.get("decay_rate", 0.995))
        self.min_importance = float(config.get("min_importance", 0.3))
        self.trigger_interval = max(1, int(config.get("trigger_interval", 5)))
        self.max_items = max(1, int(config.get("max_items", 200)))
        self.max_tokens = max(50, int(config.get("max_tokens", 800)))
        self._write_count = 0
        if self.store:
            self._long = [dict(item) for item in self.store.load_memories()]
            if self._long:
                self._next_id = max(int(item["id"]) for item in self._long) + 1
            for user_id, values in self.store.load_preferences().items():
                self._preferences[str(user_id)].update(values)

    def add_message(self, user_id: str, role: str, content: str) -> None:
        """记录短期消息；只有 user 消息才允许抽取偏好。"""
        self._short[str(user_id)].append({"role": role, "content": content, "created_at": _now()})
        if self.store:
            self.store.save_chat(str(user_id), role, content)
        if str(role) == "user":
            self.extract_preference(str(user_id), content)

    def extract_structured(self, message: str) -> list[dict[str, str]]:
        """用规则把用户句子拆成事实、偏好和约束；问题句不进入记忆。"""
        text = str(message).strip()
        if not text or re.search(r"[?？]|怎么|为什么|如何|吗$", text):
            return []
        patterns = [
            (r"我(?:叫|的名字是|姓名是)\s*([\u4e00-\u9fffA-Za-z0-9_]{1,20})", "fact", "identity"),
            (r"我(?:在|任职于)\s*([^，。,.!?]{2,30})(?:工作|上班|实习)?", "fact", "employment"),
            (r"在([^，。,.!?]{2,20}(?:公司|集团|科技|银行|大学|学院|医院|工厂|事务所|工作室))", "fact", "employment"),
            (r"我(?:住在|来自)\s*([^，。,.!?]{2,20})", "fact", "location"),
            (r"我(?:喜欢|偏好|习惯)\s*([^，。,.!?]{1,30})", "preference", "like"),
            (r"我(?:不喜欢|讨厌|不要)\s*([^，。,.!?]{1,30})", "constraint", "dislike"),
            (r"我(?:必须|需要|不能)\s*([^，。,.!?]{1,30})", "constraint", "requirement"),
        ]
        result: list[dict[str, str]] = []
        for pattern, kind, slot in patterns:
            match = re.search(pattern, text)
            if match:
                value = match.group(1).strip(" ，。,.!")
                if value:
                    result.append({"type": kind, "slot": slot, "value": value, "content": f"{slot}: {value}"})
            if len(result) >= 3:
                break
        return result

    def remember_user_message(self, user_id: str, message: str, source: str = "chat") -> list[dict]:
        """从用户消息抽取结构化记忆并入库；没有明确事实时不写长期记忆。"""
        values = self.extract_structured(message)
        saved = []
        for value in values:
            saved.append(self.store_long_term(
                str(user_id), value["content"], 0.55, value["type"],
                tags=[value["slot"]], slot_hint=value["slot"], source=source,
                confidence=0.7,
            ))
        return saved

    def save_preference(self, user_id: str, key: str, value: str) -> None:
        """保存非空用户偏好。"""
        if key.strip() and value.strip():
            self._preferences[str(user_id)][key.strip()] = value.strip()
            if self.store:
                self.store.save_preference(str(user_id), key.strip(), value.strip())

    def extract_preference(self, user_id: str, message: str) -> tuple[str, str] | None:
        """从常见中文表达中提取偏好。"""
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
        source: str = "manual",
        confidence: float = 0.6,
        source_trust: str = "user",
        valid_until: str | None = None,
    ) -> dict:
        """写入前完成去重、冲突与污染检测，再保存记忆和投影事件。"""
        if not str(content).strip():
            raise ValueError("memory content is required")
        content = str(content).strip()
        with self._lock:
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            active = [item for item in self._long if item["user_id"] == str(user_id)
                      and not item.get("quarantined") and not item.get("superseded") and not item.get("deleted_at")]
            duplicate = next((item for item in active if item.get("content_hash") == content_hash), None)
            if duplicate:
                return dict(duplicate)

            conflicts: list[dict] = []
            merged: dict | None = None
            for item in active:
                similarity = _text_similarity(content, item["content"])
                if similarity >= self.dedup_threshold:
                    # 近似重复不新建记录，只提升原记录的置信度和最近确认时间。
                    merged = item
                    break
                if similarity >= self.merge_threshold:
                    conflicts.append(item)
            if merged is not None:
                merged["confidence"] = max(float(merged.get("confidence", 0.6)), confidence)
                merged["last_confirmed"] = _now()
                merged["updated_at"] = _now()
                self._persist_update(merged)
                return dict(merged)

            injection = self._detect_injection(content)
            quarantined = injection is not None
            item = {
                "id": self._next_id, "user_id": str(user_id), "content": content,
                "importance": max(0.0, min(1.0, importance)), "embedding": [],
                "created_at": _now(), "last_accessed": _now(), "updated_at": _now(),
                "category": category or "general", "tags": tags or [], "slot_hint": slot_hint,
                "quarantined": quarantined, "quarantine_reason": injection or "",
                "superseded": False, "superseded_at": None,
                "supersedes": list(supersedes or []) + [int(conflict["id"]) for conflict in conflicts],
                "version": 1, "deleted_at": None,
                "content_hash": content_hash, "source": source,
                "embedding_model": "", "embedding_revision": "",
                "confidence": 0.1 if quarantined else max(0.0, min(1.0, confidence)),
                "source_trust": source_trust,
                "valid_until": valid_until or self._default_valid_until(),
                "last_confirmed": _now(),
                "conflict_group": f"g:{content_hash[:10]}" if conflicts else "",
            }
            if self.store:
                item["id"] = int(self.store.create_memory(item))
            self._next_id = max(self._next_id + 1, int(item["id"]) + 1)
            for old_id in item["supersedes"]:
                old = self._find(int(old_id), str(user_id))
                if old is not None and not old.get("superseded"):
                    old["superseded"] = True
                    old["superseded_at"] = _now()
                    old["updated_at"] = _now()
                    old["conflict_group"] = item["conflict_group"]
                    self._persist_update(old)
            for old in conflicts:
                old["superseded"] = True
                old["superseded_at"] = _now()
                old["updated_at"] = _now()
                old["conflict_group"] = item["conflict_group"]
                self._persist_update(old)
            self._long.append(item)
            # PostgreSQL 保存事实记录；Milvus 和 Neo4j 通过事件异步追平。
            for target in ("milvus", "neo4j"):
                self._outbox.append({
                    "id": len(self._outbox) + 1, "aggregate_id": item["id"],
                    "aggregate_version": item["version"], "event_type": "memory.upserted",
                    "target": target, "payload": dict(item), "status": "pending",
                    "attempts": 0, "created_at": _now(),
                })
            self._write_count += 1
            if self._write_count % self.trigger_interval == 0:
                # 写入达到阈值时做一次轻量合并，避免长期记忆无限增长。
                self.consolidate(str(user_id))
            return dict(item)

    def recall(self, user_id: str, query: str, top_k: int = 3, token_budget: int | None = None) -> list[dict]:
        """召回当前用户的有效记忆：词项相关度与向量排名共同打分，预算内截断。"""
        terms = set(re.findall(r"[\w\u4e00-\u9fff]", query.lower()))
        scores: dict[int, float] = {}
        local_by_id = {int(item["id"]): item for item in self._long}
        for item in self._long:
            if item["user_id"] != str(user_id) or item.get("quarantined") or item.get("superseded") or item.get("deleted_at"):
                continue
            if self._expired(item):
                continue
            content_terms = set(re.findall(r"[\w\u4e00-\u9fff]", item["content"].lower()))
            # 字符重合度归一化到 0~1，避免长句天然占优。
            overlap = len(terms & content_terms) / max(1, len(terms))
            scores[int(item["id"])] = (
                2.0 * overlap + 0.6 * _text_similarity(query, item["content"])
                + float(item["importance"]) + float(item.get("confidence", 0.6)) * 0.5
            )
        vector_ids: list[int] = []
        if self.vector_index:
            try:
                vector_ids = [int(value) for value in self.vector_index.search(str(user_id), query, max(top_k * 3, top_k))]
            except Exception:
                logger.exception("记忆向量候选召回失败，回退到词项召回")
        # 向量命中本身就是语义相关的强信号，按排名递减加分而不是直接决定顺序。
        for rank, memory_id in enumerate(vector_ids):
            scores[memory_id] = scores.get(memory_id, 0.0) + 1.5 * (0.85 ** rank)
        ranked = sorted(scores.items(), key=lambda pair: (pair[1], pair[0]), reverse=True)
        selected_ids = [memory_id for memory_id, _ in ranked[: max(top_k * 3, top_k)]]
        if self.store and selected_ids:
            # 向量或内存索引只提供候选；隔离、替代和删除以数据库当前状态为准。
            authoritative = {
                int(item["id"]): item
                for item in self.store.load_memories_by_ids(str(user_id), selected_ids)
            }
            selected = [authoritative[item_id] for item_id in selected_ids if item_id in authoritative]
        else:
            selected = [local_by_id[item_id] for item_id in selected_ids if item_id in local_by_id]
        result: list[dict] = []
        used_tokens = 0
        budget = self.max_tokens if token_budget is None else max(50, token_budget)
        for item in selected:
            if item["user_id"] != str(user_id) or item.get("quarantined") or item.get("superseded") or item.get("deleted_at"):
                continue
            tokens = _estimate_tokens(item["content"])
            if result and used_tokens + tokens > budget:
                break
            item["last_accessed"] = _now()
            result.append(dict(item))
            used_tokens += tokens
            if len(result) >= top_k:
                break
        return result

    def consolidate(self, user_id: str, now: datetime | None = None) -> dict:
        """对当前用户执行衰减、过期淘汰和近似合并，返回治理报告。"""
        current = now or datetime.now(timezone.utc)
        report = {"decayed": 0, "expired": 0, "merged": 0, "scanned": 0}
        with self._lock:
            active = [item for item in self._long if item["user_id"] == str(user_id)
                      and not item.get("superseded") and not item.get("deleted_at")]
            report["scanned"] = len(active)
            for item in active:
                age_days = max(0.0, (current - _parse_time(item["updated_at"])).total_seconds() / 86400)
                decayed = float(item["importance"]) * (self.decay_rate ** age_days)
                if abs(decayed - float(item["importance"])) > 1e-6:
                    item["importance"] = round(max(0.05, decayed), 4)
                    item["updated_at"] = current.isoformat()
                    report["decayed"] += 1
                if self._expired(item, current):
                    item["deleted_at"] = current.isoformat()
                    item["updated_at"] = current.isoformat()
                    report["expired"] += 1
                    self._persist_update(item, event_type="memory.deleted")
            # 合并：同组内保留置信度最高、时间最新的记录，其余标记替代。
            remaining = [item for item in self._long if item["user_id"] == str(user_id)
                         and not item.get("superseded") and not item.get("deleted_at") and not item.get("quarantined")]
            consumed: set[int] = set()
            for index, item in enumerate(remaining):
                if item["id"] in consumed:
                    continue
                duplicates = [other for other in remaining[index + 1:]
                              if other["id"] not in consumed and _text_similarity(item["content"], other["content"]) >= self.dedup_threshold]
                if not duplicates:
                    continue
                keeper = max([item] + duplicates, key=lambda value: (float(value.get("confidence", 0.6)), value["updated_at"]))
                for other in duplicates:
                    if other["id"] == keeper["id"]:
                        continue
                    other["superseded"] = True
                    other["superseded_at"] = current.isoformat()
                    other["updated_at"] = current.isoformat()
                    self._persist_update(other)
                    consumed.add(other["id"])
                    report["merged"] += 1
            # 数量上限按重要性淘汰，避免单用户记忆无限膨胀。
            user_items = [item for item in self._long if item["user_id"] == str(user_id)
                          and not item.get("superseded") and not item.get("deleted_at")]
            if len(user_items) > self.max_items:
                overflow = sorted(user_items, key=lambda value: (float(value["importance"]), value["updated_at"]))[:len(user_items) - self.max_items]
                for item in overflow:
                    item["deleted_at"] = current.isoformat()
                    item["updated_at"] = current.isoformat()
                    report["expired"] += 1
                    self._persist_update(item, event_type="memory.deleted")
        return report

    def state(self, user_id: str) -> dict:
        """返回指定用户的长短期记忆和偏好。"""
        return {
            "long_term": [dict(item) for item in self._long if item["user_id"] == str(user_id)],
            "short_term": list(self._short[str(user_id)]),
            "preference": dict(self._preferences[str(user_id)]),
        }

    def quarantine(self, user_id: str, memory_id: int, reason: str = "manual") -> bool:
        """隔离可疑记忆；保留原记录供审计，但不再参与召回。"""
        item = self._find(memory_id, user_id)
        if not item:
            return False
        item["quarantined"] = True
        item["quarantine_reason"] = reason or "manual"
        item["updated_at"] = _now()
        if self.store:
            self.store.set_memory_quarantine(str(user_id), memory_id, True, item["quarantine_reason"])
        return True

    def unquarantine(self, user_id: str, memory_id: int) -> bool:
        """解除记忆隔离，使其重新参与召回。"""
        item = self._find(memory_id, user_id)
        if not item:
            return False
        item["quarantined"] = False
        item["quarantine_reason"] = ""
        item["updated_at"] = _now()
        if self.store:
            self.store.set_memory_quarantine(str(user_id), memory_id, False, "")
        return True

    def quarantined(self, user_id: str) -> list[dict]:
        """列出指定用户被隔离的记忆。"""
        return [dict(item) for item in self._long if item["user_id"] == str(user_id) and item.get("quarantined")]

    def superseded(self, user_id: str) -> list[dict]:
        """列出指定用户已被替代的记忆。"""
        return [dict(item) for item in self._long if item["user_id"] == str(user_id) and item.get("superseded")]

    def resolve_conflict(self, user_id: str, keep_id: int, drop_ids: list[int] | None = None,
                         reason: str = "manual") -> dict:
        """人工裁决冲突：保留一条，其余同组记忆标记为被替代。"""
        keep = self._find(int(keep_id), str(user_id))
        if keep is None:
            return {"ok": False, "error": "memory_not_found"}
        group = str(keep.get("conflict_group") or "")
        dropped: list[int] = []
        with self._lock:
            if group:
                peers = [item for item in self._long
                         if item["user_id"] == str(user_id) and item.get("conflict_group") == group
                         and int(item["id"]) != int(keep_id) and not item.get("superseded") and not item.get("deleted_at")]
            else:
                peers = [item for item in self._long
                         if item["user_id"] == str(user_id) and int(item["id"]) in {int(value) for value in (drop_ids or [])}]
            allowed = {int(value) for value in (drop_ids or [])}
            for item in peers:
                if allowed and int(item["id"]) not in allowed:
                    continue
                item["superseded"] = True
                item["superseded_at"] = _now()
                item["updated_at"] = _now()
                item["conflict_group"] = group or item.get("conflict_group", "")
                item["supersede_reason"] = f"{reason} -> keep #{int(keep_id)}"
                self._persist_update(item)
                dropped.append(int(item["id"]))
            if keep.get("quarantined"):
                keep["quarantined"] = False
                keep["quarantine_reason"] = ""
            keep["confidence"] = max(float(keep.get("confidence", 0.6)), 0.8)
            keep["last_confirmed"] = _now()
            keep["updated_at"] = _now()
            keep["conflict_group"] = ""
            self._persist_update(keep)
        return {"ok": True, "keep": int(keep_id), "dropped": dropped, "conflict_group": group}

    def conflicts(self, user_id: str) -> list[dict]:
        """按冲突组聚合仍在生效的记忆，便于人工核对。"""
        groups: dict[str, list[dict]] = defaultdict(list)
        for item in self._long:
            if item["user_id"] != str(user_id) or item.get("deleted_at"):
                continue
            group = item.get("conflict_group") or ""
            if group:
                groups[group].append({key: item.get(key) for key in ("id", "content", "confidence", "superseded", "source", "updated_at")})
        return [{"conflict_group": key, "items": value} for key, value in groups.items() if len(value) > 1]

    def pending_events(self) -> list[dict]:
        """列出内存模式下尚未处理的投影事件。"""
        return [dict(event) for event in self._outbox if event["status"] == "pending"]

    def mark_event_processed(self, event_id: int) -> None:
        """把内存投影事件标记为已处理。"""
        for event in self._outbox:
            if event["id"] == event_id:
                event["status"] = "processed"
                event["processed_at"] = _now()
                return

    def projection_status(self) -> dict:
        """汇总本地投影队列状态；数据库模式下叠加仓储统计。"""
        pending = len([event for event in self._outbox if event["status"] == "pending"])
        result = {"mode": "postgres" if self.store else "memory", "pending": pending, "memory_events": len(self._outbox)}
        if self.store and hasattr(self.store, "outbox_stats"):
            result.update(self.store.outbox_stats())
        return result

    def reconcile(self) -> dict:
        """重放死信事件；本地模式只返回可对账数量。"""
        if self.store and hasattr(self.store, "requeue_dead_outbox"):
            return {"requeued": int(self.store.requeue_dead_outbox())}
        return {"requeued": 0, "mode": "memory"}

    def _find(self, memory_id: int, user_id: str | None = None) -> dict | None:
        """按标识查找记忆，并可附加用户隔离条件。"""
        return next((
            item for item in self._long
            if item["id"] == memory_id and (user_id is None or item["user_id"] == str(user_id))
        ), None)

    def _default_valid_until(self) -> str:
        """按 TTL 配置生成默认有效期。"""
        return (datetime.now(timezone.utc) + timedelta(days=self.ttl_days)).isoformat().replace("+00:00", "Z")

    def _expired(self, item: dict, now: datetime | None = None) -> bool:
        """判断记忆是否已过期：显式有效期或低重要性的 TTL 淘汰。"""
        current = now or datetime.now(timezone.utc)
        valid_until = item.get("valid_until")
        if valid_until:
            try:
                if _parse_time(valid_until) < current:
                    return True
            except ValueError:
                pass
        age_days = (current - _parse_time(item.get("updated_at") or item.get("created_at") or _now())).total_seconds() / 86400
        return age_days > self.ttl_days and float(item.get("importance", 0.5)) < self.min_importance

    def _persist_update(self, item: dict, event_type: str = "memory.updated") -> None:
        """把治理结果写回仓储；仓储不支持时保留内存状态。"""
        if self.store and hasattr(self.store, "update_memory"):
            try:
                self.store.update_memory(item, event_type)
            except Exception:
                logger.exception("记忆治理结果持久化失败：%s", item.get("id"))

    @staticmethod
    def _detect_injection(content: str) -> str | None:
        """返回命中的污染类型；未命中返回 None。"""
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(content):
                return "prompt_injection"
        return None


def _parse_time(value: str) -> datetime:
    """解析 ISO 时间并统一为 UTC 时区。"""
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
