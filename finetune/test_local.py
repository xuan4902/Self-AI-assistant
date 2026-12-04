#!/usr/bin/env python3
"""验证本地服务是否真的活着：拉模型列表 + 打几道题 + 打耗时。

为什么单独写这个？
    serve_local.py 是前台长驻进程，起来之后那个窗口就被占住了，没法在里面敲命令。
    「服务起来了吗、能答吗」只能从另一个窗口验证——这个脚本就是那个「另一个窗口」。

用法：
    python test_local.py
    python test_local.py --port 8080 --n 3
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request

QUESTIONS = [
    "项目延期了，怎么跟领导说？",
    "这个方案还有哪些风险？",
    "明天要汇报，帮我起个头。",
    "这段代码为什么跑得慢？",
    "周报里这块该怎么写？",
]


def post(url: str, payload: dict, timeout: int = 180) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--n", type=int, default=3, help="问几道题")
    ap.add_argument("--system", default="你是简洁的 AI 助手。")
    args = ap.parse_args()

    base = f"http://{args.host}:{args.port}"
    try:
        with urllib.request.urlopen(f"{base}/v1/models", timeout=10) as resp:
            info = json.loads(resp.read().decode())
        model = info["data"][0]["id"]
    except Exception as exc:                      # noqa: BLE001  连不上时给一句人话
        print(f"[连不上] {base} 没有响应：{exc}")
        print("先确认服务窗口里出现了 serving on ...，再确认端口一致（默认 8080）")
        return 1

    print(f"[OK] 服务在线，模型名：{model}\n")
    for index, q in enumerate(QUESTIONS[: args.n], 1):
        started = time.time()
        try:
            out = post(f"{base}/v1/chat/completions", {
                "model": model,
                "messages": [{"role": "system", "content": args.system},
                             {"role": "user", "content": q}],
                "temperature": 0.7, "max_tokens": 256, "stream": False,
            })
        except urllib.error.HTTPError as exc:
            print(f"[{index}] HTTP {exc.code}：{exc.read().decode()[:200]}")
            continue
        answer = out["choices"][0]["message"]["content"].strip()
        print(f"[{index}] 问：{q}")
        print(f"     答：{answer}   （{time.time() - started:.1f}s）\n")

    print("看什么：句子是不是短、结论是不是在前、有没有「首先其次总之」这种 AI 腔。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
