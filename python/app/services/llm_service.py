"""OpenAI-compatible chat and embedding client with deterministic fallback."""

from __future__ import annotations

import json
from typing import AsyncIterator

import httpx


class LLMClient:
    def __init__(self, api_url: str = "", api_key: str = "", model: str = "", fast_model: str = "", temperature: float = 1.0) -> None:
        self.api_url = api_url
        self.api_key = api_key
        self.model = model
        self.fast_model = fast_model or model
        self.temperature = temperature

    @property
    def available(self) -> bool:
        return bool(self.api_url and self.api_key and self.api_key != "." and self.model)

    async def chat(self, user_message: str, system_prompt: str = "", fast: bool = False) -> str:
        if not self.available:
            return f"Mock 回答：{user_message}"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_message})
        payload = {"model": self.fast_model if fast else self.model, "messages": messages, "temperature": self.temperature}
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(self.api_url, headers=self._headers(), json=payload)
            response.raise_for_status()
            data = response.json()
        return data["choices"][0]["message"]["content"]

    async def stream(self, user_message: str, system_prompt: str = "") -> AsyncIterator[str]:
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
                        yield content

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
