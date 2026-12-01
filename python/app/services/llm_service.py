"""模型客户端：调用 OpenAI 兼容接口，未配置密钥时提供确定性模拟响应。"""

from __future__ import annotations

import json
import re
import time
from typing import AsyncIterator

import httpx

from app.core.metrics import METRICS


class LLMClient:
    """封装模型的普通对话和流式对话接口。"""

    def __init__(self, api_url: str = "", api_key: str = "", model: str = "", fast_model: str = "",
                 temperature: float = 1.0, cost_prompt_per_1k: float = 0.0,
                 cost_completion_per_1k: float = 0.0) -> None:
        """保存模型连接和生成参数。"""
        self.api_url = api_url
        self.api_key = api_key
        self.model = model
        self.fast_model = fast_model or model
        self.temperature = temperature
        self.cost_prompt_per_1k = max(0.0, float(cost_prompt_per_1k))
        self.cost_completion_per_1k = max(0.0, float(cost_completion_per_1k))

    def _observe_cost(self, prompt_tokens: int, completion_tokens: int) -> None:
        """按配置单价换算成本；未配置价格时只记录 token，不伪造金额。"""
        cost = (prompt_tokens * self.cost_prompt_per_1k + completion_tokens * self.cost_completion_per_1k) / 1000
        if cost > 0:
            METRICS.inc("agi_llm_cost_usd_total", value=cost)

    @property
    def available(self) -> bool:
        """判断模型服务配置是否可用。"""
        return bool(self.api_url and self.api_key and self.api_key != "." and self.model)

    async def chat(self, user_message: str, system_prompt: str = "", fast: bool = False) -> str:
        """发起一次对话；未配置服务时返回稳定模拟结果。"""
        if not self.available:
            return f"Mock 回答：{user_message}"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_message})
        payload = {"model": self.fast_model if fast else self.model, "messages": messages, "temperature": self.temperature}
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                response = await client.post(self.api_url, headers=self._headers(), json=payload)
                response.raise_for_status()
                data = response.json()
            answer = data["choices"][0]["message"]["content"]
        except Exception:
            METRICS.inc("agi_llm_calls_total", status="error")
            raise
        finally:
            METRICS.observe("agi_llm_latency", (time.perf_counter() - started) * 1000)
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or _estimate_tokens(user_message) + _estimate_tokens(system_prompt))
        completion_tokens = int(usage.get("completion_tokens") or _estimate_tokens(answer))
        METRICS.inc("agi_llm_calls_total", status="ok")
        METRICS.inc("agi_llm_tokens_total", value=prompt_tokens, direction="prompt")
        METRICS.inc("agi_llm_tokens_total", value=completion_tokens, direction="completion")
        self._observe_cost(prompt_tokens, completion_tokens)
        return answer

    async def stream(self, user_message: str, system_prompt: str = "") -> AsyncIterator[str]:
        """逐段返回模型输出，并兼容本地模拟模式。"""
        if not self.available:
            answer = await self.chat(user_message, system_prompt)
            for index in range(0, len(answer), 12):
                yield answer[index:index + 12]
            return
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_message})
        payload = {"model": self.model, "messages": messages, "temperature": self.temperature, "stream": True}
        started = time.perf_counter()
        completion: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                async with client.stream("POST", self.api_url, headers=self._headers(), json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        value = line[5:].strip()
                        if value == "[DONE]":
                            break
                        try:
                            content = json.loads(value)["choices"][0]["delta"].get("content", "")
                        except (KeyError, IndexError, json.JSONDecodeError):
                            content = ""
                        if content:
                            completion.append(content)
                            yield content
        except Exception:
            METRICS.inc("agi_llm_calls_total", status="error")
            raise
        finally:
            METRICS.observe("agi_llm_latency", (time.perf_counter() - started) * 1000)
            prompt_tokens = _estimate_tokens(user_message) + _estimate_tokens(system_prompt)
            completion_tokens = _estimate_tokens("".join(completion))
            METRICS.inc("agi_llm_tokens_total", value=prompt_tokens, direction="prompt")
            METRICS.inc("agi_llm_tokens_total", value=completion_tokens, direction="completion")
            self._observe_cost(prompt_tokens, completion_tokens)
        METRICS.inc("agi_llm_calls_total", status="ok")

    def _headers(self) -> dict:
        """构造模型请求所需的认证头。"""
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}


def _estimate_tokens(text: str) -> int:
    """粗略估算 token，供应商未返回 usage 时也能观测成本量级。"""
    chinese = len(re.findall(r"[\u4e00-\u9fff]", str(text)))
    latin = len(re.findall(r"[A-Za-z0-9_]+", str(text)))
    return max(1, chinese + latin * 2)
