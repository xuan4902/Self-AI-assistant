"""A/B 对比：基座 vs 微调后。

为什么拆成两段跑？
    8GB 显存塞不下两个 4B 模型（各约 4GB，加上开销必 OOM）。
    所以先生成基座的答案存成文件，再关掉基座、起微调版生成第二份，最后离线对比。
    —— 这也是真实评测的标准做法：生成和打分分离，打分不占显存。

三步走：
    1) python eval_ab.py gen --url http://127.0.0.1:8080/v1/chat/completions --model qwen3-base --out answers_base.json
    2) python eval_ab.py gen --url http://127.0.0.1:8080/v1/chat/completions --model agi-saber-tone --out answers_tuned.json
    3) python eval_ab.py compare --a answers_base.json --b answers_tuned.json --reference data/tone_eval.jsonl --out eval_report.md

打分维度：
    像不像    与 held-out 你自己的原文在「字符二元组」上的重合率，越高越像
    句均长    平均每句字数，反映短句 / 长句习惯
    口语密度  逗号 + 语气词占比，反映「说话感」
    复读率    与问题原文的重合度，太高说明模型在抄题干
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path

MODAL = "啊呀吧呢嘛哈哦诶嘿呗啦嗯噢"


def call(url: str, model: str, prompt: str, system: str, temperature: float = 0.7) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "temperature": temperature,
        "stream": False,
        "max_tokens": 512,
    }
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"}, method="POST")
    with urllib.request.urlopen(request, timeout=180) as resp:
        return json.loads(resp.read().decode())["choices"][0]["message"]["content"].strip()


def bigrams(text: str) -> set[str]:
    """字符二元组集合。不切词也能近似衡量「用词习惯」是否一致。"""
    text = re.sub(r"[\s，。！？、,.!?;:：；\"“”'‘’()（）]", "", text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def stats(text: str, prompt: str) -> dict[str, float]:
    sentences = [s for s in re.split(r"[。！？!?]", text) if s.strip()]
    avg_sent = sum(len(s) for s in sentences) / max(len(sentences), 1)
    oral = (text.count("，") + sum(text.count(w) for w in MODAL)) / max(len(text), 1)
    overlap = len(bigrams(text) & bigrams(prompt)) / max(len(bigrams(prompt)), 1)
    return {"len": float(len(text)), "avg_sent": avg_sent, "oral": oral, "copy": overlap}


def cmd_gen(args: argparse.Namespace) -> None:
    prompts = [json.loads(line)["prompt"] for line in Path(args.prompts).read_text(encoding="utf-8").splitlines() if line.strip()]
    results = []
    for index, prompt in enumerate(prompts, 1):
        answer = call(args.url, args.model, prompt, args.system)
        results.append({"prompt": prompt, "answer": answer})
        print(f"[{index}/{len(prompts)}] {prompt[:24]} -> {answer[:30]}…")
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入 {args.out}（{len(results)} 条）")


def cmd_compare(args: argparse.Namespace) -> None:
    rows_a = json.loads(Path(args.a).read_text(encoding="utf-8"))
    rows_b = json.loads(Path(args.b).read_text(encoding="utf-8")) if args.b else []
    ref_grams: set[str] = set()
    if args.reference:
        ref_text = "".join(json.loads(line).get("output", "")
                           for line in Path(args.reference).read_text(encoding="utf-8").splitlines() if line.strip())
        ref_grams = bigrams(ref_text)

    lines = ["# A/B 评测报告", "", f"- A：{args.a}", f"- B：{args.b or '(未提供)'}", ""]
    agg = {"a": [], "b": []}
    for index, row in enumerate(rows_a, 1):
        prompt, answer_a = row["prompt"], row["answer"]
        answer_b = rows_b[index - 1]["answer"] if rows_b and index <= len(rows_b) else ""
        sa = stats(answer_a, prompt)
        agg["a"].append(sa)
        lines += [f"## {index}. {prompt}", "", f"**【A】** {answer_a}", ""]
        if answer_b:
            sb = stats(answer_b, prompt)
            agg["b"].append(sb)
            lines += [f"**【B】** {answer_b}", ""]
            if ref_grams:
                like_a = len(bigrams(answer_a) & ref_grams) / max(len(bigrams(answer_a)), 1)
                like_b = len(bigrams(answer_b) & ref_grams) / max(len(bigrams(answer_b)), 1)
                lines += [f"> 与你原文的用词重合：A {like_a:.1%} / B {like_b:.1%}", ""]
        lines += ["", "---", ""]

    def mean(rows: list[dict[str, float]], key: str) -> float:
        return sum(r[key] for r in rows) / max(len(rows), 1)

    lines += ["## 汇总", "", "| 指标 | A | B |", "| --- | --- | --- |"]
    for key, label in (("len", "平均字数"), ("avg_sent", "句均长"), ("oral", "口语密度"), ("copy", "复读题干率")):
        lines.append(f"| {label} | {mean(agg['a'], key):.2f} | {mean(agg['b'], key):.2f} |" if agg["b"]
                     else f"| {label} | {mean(agg['a'], key):.2f} | - |")
    lines += ["", "> 分数只做参考，最终判断靠你自己读：像不像我 / 有没有 AI 味 / 答对没有，各打 1~5 分。"]
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写入 {args.out}")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    gen = sub.add_parser("gen", help="生成某个模型的答案，存成 json")
    gen.add_argument("--url", required=True)
    gen.add_argument("--model", required=True)
    gen.add_argument("--prompts", default="data/eval_prompts.jsonl")
    gen.add_argument("--system", default="你是简洁的 AI 助手。")
    gen.add_argument("--out", required=True)
    gen.set_defaults(func=cmd_gen)

    cmp_ = sub.add_parser("compare", help="离线对比两份答案")
    cmp_.add_argument("--a", required=True)
    cmp_.add_argument("--b", default="")
    cmp_.add_argument("--reference", default="", help="held-out 原文 jsonl（带 output 字段）")
    cmp_.add_argument("--out", default="eval_report.md")
    cmp_.set_defaults(func=cmd_compare)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
