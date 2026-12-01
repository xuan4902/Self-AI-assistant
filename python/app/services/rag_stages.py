"""RAG 可选阶段：历史感知查询改写、候选精排与引用校验。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from app.services.llm_service import LLMClient


logger = logging.getLogger(__name__)

_QUESTION_WORDS = re.compile(r"(请问|请帮我|是什么|有哪些|怎么样|如何|为什么|多少|哪些|是否|能不能|可以吗|吗|呢)")
_PRONOUNS = re.compile(r"(它|他|她|该|这个|那个|上述|其|此|这|那)")


def tokenize(text: str) -> set[str]:
    """提取拉丁词、汉字和中文双字词，供本地相关性打分使用。"""
    latin = re.findall(r"[A-Za-z0-9_]+", text.lower())
    chinese = re.findall(r"[\u4e00-\u9fff]", text)
    bigrams = ["".join(chinese[index:index + 2]) for index in range(max(0, len(chinese) - 1))]
    return set(latin + chinese + bigrams)


class QueryRewriter:
    """保留原查询的前提下扩展多查询，避免改写引入不可召回的新实体。"""

    def __init__(self, llm: LLMClient | None = None, max_queries: int = 3) -> None:
        """设置模型客户端与目标查询数量。"""
        self.llm = llm
        self.max_queries = max(1, max_queries)

    def expand(self, question: str, history: list[dict] | None = None) -> list[str]:
        """用确定性规则完成指代消解和关键词变体。"""
        question = question.strip()
        if not question:
            return []
        queries = [question]
        last_user = ""
        for item in reversed(history or []):
            if item.get("role") == "user" and item.get("content"):
                last_user = str(item["content"])
                break
        if last_user and _PRONOUNS.search(question) and question != last_user:
            queries.append(f"{last_user[:120]} {question}")
        keywords = _QUESTION_WORDS.sub(" ", question)
        keywords = re.sub(r"\s+", " ", keywords).strip(" ，。,.!?")
        if keywords and keywords != question:
            queries.append(keywords)
        return self._dedupe(queries)[: self.max_queries]

    async def expand_async(self, question: str, history: list[dict] | None = None) -> list[str]:
        """优先使用快模型生成多查询，失败时回退规则改写。"""
        fallback = self.expand(question, history)
        if self.llm is None or not getattr(self.llm, "available", False):
            return fallback
        context = "\n".join(f"{item.get('role')}: {item.get('content', '')[:160]}" for item in (history or [])[-4:])
        prompt = (
            f"根据对话历史改写检索查询，输出 JSON 字符串数组，最多 {self.max_queries} 条，"
            "必须包含原始问题，不要解释。"
        )
        try:
            raw = await self.llm.chat(f"历史：\n{context}\n原问题：{question}", prompt, fast=True)
            match = re.search(r"\[[^\]]*\]", str(raw))
            if not match:
                raise ValueError("rewrite output is not a JSON array")
            values = json.loads(match.group(0))
            values = [str(value).strip() for value in values if str(value).strip()]
            return self._dedupe([question] + values)[: self.max_queries]
        except Exception as error:
            logger.warning("查询改写失败，使用规则改写：%s", error)
            return fallback

    @staticmethod
    def _dedupe(values: list[str]) -> list[str]:
        """按首次出现顺序去重，并过滤空串。"""
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            key = value.strip().lower()
            if key and key not in seen:
                seen.add(key)
                result.append(value.strip())
        return result


@dataclass
class Candidate:
    """精排阶段的统一候选结构。"""
    chunk_id: str
    content: str
    score: float
    source: dict = field(default_factory=dict)


class Reranker:
    """对召回候选做本地词项打分，配置模型时再执行 LLM listwise 精排。"""

    def __init__(self, llm: LLMClient | None = None, preview_len: int = 200) -> None:
        """设置模型客户端和候选预览长度。"""
        self.llm = llm
        self.preview_len = max(50, preview_len)

    def local_order(self, question: str, candidates: list[Candidate]) -> list[Candidate]:
        """按原检索分与词项覆盖度加权排序。"""
        query_terms = tokenize(question)
        scored = []
        for candidate in candidates:
            overlap = len(query_terms & tokenize(candidate.content)) / max(1, len(query_terms))
            score = 0.7 * float(candidate.score) + 0.3 * overlap
            scored.append((score, candidate))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [candidate for _, candidate in scored]

    async def rerank(self, question: str, candidates: list[Candidate], top_k: int) -> tuple[list[Candidate], str]:
        """执行精排并返回最终候选；模型失败时静默降级到本地排序。"""
        ordered = self.local_order(question, candidates)
        if self.llm is None or not getattr(self.llm, "available", False) or not ordered:
            return ordered[:top_k], "local"
        previews = "\n".join(
            f"[{index}] {candidate.content[:self.preview_len]}" for index, candidate in enumerate(ordered)
        )
        prompt = "按与问题的相关性排序，只输出编号数组（如 [0,2,1]），不要解释。"
        try:
            raw = await self.llm.chat(f"问题：{question}\n候选：\n{previews}", prompt, fast=True)
            match = re.search(r"\[[\d,\s]*\]", str(raw))
            if not match:
                raise ValueError("rerank output is not an index array")
            indices = json.loads(match.group(0))
            unique = []
            for index in indices:
                index = int(index)
                if 0 <= index < len(ordered) and index not in unique:
                    unique.append(index)
            if not unique:
                raise ValueError("rerank returned empty order")
            ordered = [ordered[index] for index in unique] + [item for index, item in enumerate(ordered) if index not in unique]
            return ordered[:top_k], "llm"
        except Exception as error:
            logger.warning("LLM 精排失败，使用本地排序：%s", error)
            return ordered[:top_k], "local-fallback"


@dataclass
class CitationReport:
    """引用校验结果：只允许引用授权候选内的来源编号。"""
    cited: list[str]
    invalid: list[str]
    coverage: float

    @property
    def valid(self) -> bool:
        """引用存在且全部可回溯到候选。"""
        return bool(self.cited) and not self.invalid


class CitationVerifier:
    """从答案中提取方括号来源编号，并与检索候选逐一核对。"""

    pattern = re.compile(r"\[([^\[\]]+:[^\[\]]+)\]")

    def verify(self, answer: str, allowed: set[str]) -> CitationReport:
        """返回有效引用、无效引用和引用覆盖率。"""
        cited = list(dict.fromkeys(self.pattern.findall(str(answer))))
        invalid = [item for item in cited if item not in allowed]
        coverage = len([item for item in cited if item in allowed]) / len(allowed) if allowed else 0.0
        return CitationReport(cited, invalid, round(coverage, 4))

    def ensure(self, answer: str, allowed: set[str], refusal: str = "依据不足，无法给出带有效来源的可靠回答。") -> str:
        """答案缺少有效引用时统一拒答，避免无依据生成。"""
        report = self.verify(answer, allowed)
        if not report.valid:
            return refusal
        return answer
