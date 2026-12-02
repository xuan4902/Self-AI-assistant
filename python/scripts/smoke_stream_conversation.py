"""流式会话冒烟：验证 SSE token 增量、服务端落库与跨轮历史。

用法：python scripts/smoke_stream_conversation.py --username eval_x --password 'Eval#123456'
"""

from __future__ import annotations

import argparse
import json
import sys

import httpx

BASE = "http://127.0.0.1:8090"


def login(username: str, password: str) -> str:
    """登录并返回访问令牌。"""
    response = httpx.post(f"{BASE}/api/auth/login", json={"username": username, "password": password}, timeout=20)
    response.raise_for_status()
    return response.json()["token"]


def main() -> int:
    """跑一轮流式对话并核对服务端消息。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()
    token = login(args.username, args.password)
    headers = {"Authorization": f"Bearer {token}"}

    conversation = httpx.post(f"{BASE}/api/conversations", headers=headers, json={}, timeout=20).json()
    conversation_id = conversation["id"]
    print(f"会话 {conversation_id}")

    payload = {"message": "用一句话说明什么是 RRF 融合。", "use_rag": False, "conversation_id": conversation_id}
    tokens = 0
    answer = ""
    events = set()
    with httpx.stream("POST", f"{BASE}/api/chat/stream", headers=headers, json=payload, timeout=120) as response:
        response.raise_for_status()
        event_name = ""
        for line in response.iter_lines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            data = json.loads(line[5:].strip())
            events.add(event_name)
            if event_name == "token":
                tokens += 1
                answer += data.get("content", "")
            elif event_name == "done":
                answer = data.get("answer") or answer
    print(f"token 事件 {tokens} 个，最终答案 {len(answer)} 字")
    print(answer[:200])

    detail = httpx.get(f"{BASE}/api/conversations/{conversation_id}", headers=headers, timeout=20).json()
    roles = [item["role"] for item in detail["messages"]]
    print(f"服务端消息：{roles}")
    if roles != ["user", "assistant"]:
        print("FAIL: 消息未按 user/assistant 落库")
        return 1

    follow = {"message": "我刚才问了什么？", "use_rag": False, "conversation_id": conversation_id}
    response = httpx.post(f"{BASE}/api/chat", headers=headers, json=follow, timeout=180)
    response.raise_for_status()
    print("追问回答：", response.json()["answer"][:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
