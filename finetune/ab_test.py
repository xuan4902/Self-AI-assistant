#!/usr/bin/env python3
"""一条命令跑完 A/B 验收：基座答案 -> 微调答案 -> 对比报告。

为什么必须分两趟？
    RTX 4060 Laptop 只有 8GB 显存，一个 4B 模型 4bit 加载就占 3.3GB，
    两个同时挂必然 OOM。所以「生成」和「对比」必须分开：
        第 1 趟：起基座 -> 生成 30 条答案 -> 关掉
        第 2 趟：起微调 -> 生成 30 条答案 -> 关掉
        第 3 趟：纯 CPU 读两份 json 打分（不占显存）

为什么用 8086 端口而不是 8080？
    避免和你手动开的服务撞端口。脚本自己起、自己关，跑完不留进程。

用法（在 finetune 目录下）：
    python ab_test.py                    # 完整跑：基座 + 微调 + 报告
    python ab_test.py --limit 5          # 只用前 5 道题，快速验证脚本能跑
    python ab_test.py --only tuned       # 只跑微调那一趟（基座文件已存在时）
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODEL = "E:/models/Qwen3-4B-Instruct-2507"
ADAPTER = "saves/qwen3-4b-tone"
PY = sys.executable


def port_open(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=3) as resp:
            return bool(json.loads(resp.read().decode())["data"])
    except Exception:
        return False


def wait_server(port: int, timeout: int = 360) -> bool:
    """4bit 加载要 40~120 秒，内存紧的时候会明显变慢，给足 6 分钟。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(3)
    return False


def kill_tree(proc: subprocess.Popen) -> None:
    """Windows 上 python 会拉起子进程，必须 taskkill /T 整棵树，不然显存不释放。"""
    if proc.poll() is not None:
        return
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                   capture_output=True, text=True)
    for _ in range(20):
        if proc.poll() is not None:
            return
        time.sleep(1)
    proc.kill()                                   # taskkill 没杀掉时兜底
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass


def tail(path: Path, n: int = 12) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="ignore").splitlines()[-n:])
    except FileNotFoundError:
        return "(没有日志)"


def run_pass(port: int, adapter: str | None, model_name: str, prompts: Path, out: Path) -> None:
    label = "微调版" if adapter else "基座"
    print(f"\n=== 第 {2 if adapter else 1} 趟：{label} ===")

    cmd = [PY, "serve_local.py", "--model", MODEL, "--port", str(port)]
    if adapter:
        cmd += ["--adapter", str(ROOT / adapter)]

    # 服务日志落盘：进程没起来时能直接看到是 OOM 还是别的原因，而不是干等
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"serve_{port}.log"
    with log_path.open("w", encoding="utf-8") as logf:
        proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT)

        try:
            if not wait_server(port):
                print(f"[失败] {label} 没起来。日志最后几行：\n{tail(log_path)}")
                return
            print(f"{label} 已就绪，开始生成答案……")
            subprocess.run([PY, "eval_ab.py", "gen",
                            "--url", f"http://127.0.0.1:{port}/v1/chat/completions",
                            "--model", model_name,
                            "--prompts", str(prompts),
                            "--out", str(out)], cwd=str(ROOT), check=False)
        finally:
            print(f"关闭 {label}，释放显存……")
            kill_tree(proc)
            time.sleep(3)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8086)
    ap.add_argument("--prompts", default="data/eval_prompts_synth.jsonl")
    ap.add_argument("--reference", default="data/tone_eval.jsonl")
    ap.add_argument("--limit", type=int, default=0, help="只用前 N 道题（0=全部）")
    ap.add_argument("--only", choices=["both", "base", "tuned"], default="both")
    args = ap.parse_args()

    if port_open(args.port):
        print(f"端口 {args.port} 已被占用，换个端口：python ab_test.py --port 8087")
        return 1

    prompts = ROOT / args.prompts
    rows = [json.loads(l) for l in prompts.read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.limit:
        rows = rows[: args.limit]
        trimmed = ROOT / "data" / f"eval_prompts_ab{args.limit}.jsonl"
        trimmed.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        prompts = trimmed
    print(f"题目 {len(rows)} 道，端口 {args.port}，输出目录 {ROOT}")

    if args.only in ("both", "base"):
        run_pass(args.port, None, "qwen3-base", prompts, ROOT / "answers_base.json")
    if args.only in ("both", "tuned"):
        run_pass(args.port, ADAPTER, "agi-saber-tone", prompts, ROOT / "answers_tuned.json")

    base, tuned = ROOT / "answers_base.json", ROOT / "answers_tuned.json"
    if not tuned.exists():
        print("[中断] 没有 answers_tuned.json，无法对比")
        return 1

    compare_cmd = [PY, "eval_ab.py", "compare", "--a", str(base if base.exists() else tuned),
                   "--b", str(tuned) if base.exists() else "",
                   "--reference", str(ROOT / args.reference),
                   "--out", str(ROOT / "eval_report.md")]
    print("\n=== 第 3 趟：离线打分（不占显存）===")
    subprocess.run(compare_cmd, cwd=str(ROOT), check=False)
    print(f"\n报告：{ROOT / 'eval_report.md'}")
    print("打开它逐条读：A=基座，B=微调。给每条打 1~5 分（像不像 / AI 味 / 答对没）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
