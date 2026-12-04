#!/usr/bin/env python3
"""问本地模型一句话，并保证「你看到的这次答案就是这次问的」。

为什么要专门写这个？
    用 curl -s ... -o out.json 那套手搓命令，有两个坑会让人误判：
      1) curl 用 -s 时，连不上服务器也一声不吭（exit 7），
      2) -o 指定的文件在请求失败时不会被覆盖，于是你读到的是上一次的旧答案。
    看起来就像「模型永远回同一句话」。这个脚本把这两件事都堵死了：
      连不上就明确报错退出，拿到的答案就是这一次的。

用法：
    python ask.py 讲个笑话
    python ask.py 项目延期了怎么跟领导说 --port 8080
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt", help="要问的话")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--system", default="你是简洁的 AI 助手。")
    ap.add_argument("--temp", type=float, default=0.7)
    args = ap.parse_args()

    base = f"http://{args.host}:{args.port}"

    # 先确认服务活着：连不上就直接说清楚，而不是安静地返回一个空答案
    try:
        with urllib.request.urlopen(f"{base}/v1/models", timeout=5) as resp:
            model = json.loads(resp.read().decode())["data"][0]["id"]
    except Exception as exc:                      # noqa: BLE001
        print(f"[没连上] {base} 无响应：{exc}")
        print("先在一个窗口里跑  .\\serve.bat  ，等出现 serving on ... 再问。")
        return 1

    payload = {
        "model": model,
        "messages": [{"role": "system", "content": args.system},
                     {"role": "user", "content": args.prompt}],
        "temperature": args.temp,
        "max_tokens": 256,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            out = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"[HTTP {exc.code}] {exc.read().decode('utf-8', 'ignore')[:300]}")
        return 1

    print(f"问：{args.prompt}")
    print(f"答：{out['choices'][0]['message']['content'].strip()}")
    print(f"（模型 {out.get('model')} · 本次时间戳 {out.get('created')}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
