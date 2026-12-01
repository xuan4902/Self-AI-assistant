"""A/B 对比：基座 vs 微调后，同一批问题并排输出，顺带算几个文风客观指标。

用法（两个服务都起好之后）：
    python eval_ab.py --prompts data/eval_prompts.jsonl \
        --url-a http://127.0.0.1:8080/v1/chat/completions --model-a qwen3-base \
        --url-b http://127.0.0.1:8081/v1/chat/completions --model-b agi-saber-tone \
        --reference data/tone_eval.jsonl --out eval_report.md

指标说明：
    风格相似度 = 与 held-out 你自己的原文在「字符二元组」上的 Jaccard，越高越像
    句均长     = 平均每句字数，直接反映「短句 / 长句」习惯
    口语密度   = 逗号+语气词占比，反映「说话感」
    复读率     = 与问题原文的重合度，太高说明模型在抄题干
"""

from __future__ import annotations

import argparse
import json
import re
import time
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
    text = re.sub(r"[\s，。！？、,.!?;:：；\"“”'‘’()（）]", "", text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def stats(text: str, prompt: str) -> dict[str, float]:
    sentences = [s for s in re.split(r"[。！？!?]", text) if s.strip()]
    avg_sent = sum(len(s) for s in sentences) / max(len(sentences), 1)
    oral = (text.count("，") + sum(text.count(w) for w in MODAL)) / max(len(text), 1)
    overlap = len(bigrams(text) & bigrams(prompt)) / max(len(bigrams(prompt)), 1)
    return {"len": float(len(text)), "avg_sent": avg_sent, "oral": oral, "copy": overlap}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompts", required=True, help="jsonl，每行 {\"prompt\": \"...\"}")
    parser.add_argument("--url-a", required=True)
    parser.add_argument("--model-a", required=True)
    parser.add_argument("--url-b", default="")
    parser.add_argument("--model-b", default="")
    parser.add_argument("--reference", default="", help="held-out 原文 jsonl（带 output 字段）")
    parser.add_argument("--system", default="你是简洁的 AI 助手。")
    parser.add_argument("--out", default="eval_report.md")
    args = parser.parse_args()

    prompts = [json.loads(line)["prompt"] for line in Path(args.prompts).read_text(encoding="utf-8").splitlines() if line.strip()]
    ref_text = ""
    if args.reference:
        rows = [json.loads(line) for line in Path(args.reference).read_text(encoding="utf-8").splitlines() if line.strip()]
        ref_text = "".join(r.get("output", "") for r in rows)
        ref_grams = bigrams(ref_text)
    else:
        ref_grams = set()

    lines = ["# A/B 评测报告", "", f"- 基座：{args.model_a}", f"- 微调：{args.model_b or '(未配置)'}", ""]
    agg = {"a": [], "b": []}
    for index, prompt in enumerate(prompts, 1):
        answer_a = call(args.url_a, args.model_a, prompt, args.system)
        answer_b = call(args.url_b, args.model_b, prompt, args.system) if args.url_b else ""
        sa, sb = stats(answer_a, prompt), stats(answer_b, prompt) if answer_b else None
        agg["a"].append(sa)
        if sb:
            agg["b"].append(sb)
        lines += [f"## {index}. {prompt}", "", f"**【基座】** {answer_a}", ""]
        if answer_b:
            lines += [f"**【微调】** {answer_b}", ""]
        if ref_grams and sb:
            like_a = len(bigrams(answer_a) & ref_grams) / max(len(bigrams(answer_a)), 1)
            like_b = len(bigrams(answer_b) & ref_grams) / max(len(bigrams(answer_b)), 1)
            lines += [f"> 与你的原文相似度：基座 {like_a:.2%} / 微调 {like_b:.2%}", ""]
        lines += ["", "---", ""]

    def mean(values: list[dict[str, float]], key: str) -> float:
        return sum(v[key] for v in values) / max(len(values), 1)

    lines += ["## 汇总", "", "| 指标 | 基座 | 微调 |", "| --- | --- | --- |"]
    for key, label in (("len", "平均字数"), ("avg_sent", "句均长"), ("oral", "口语密度"), ("copy", "复读题干率")):
        lines.append(f"| {label} | {mean(agg['a'], key):.2f} | {mean(agg['b'], key):.2f} |" if agg["b"] else f"| {label} | {mean(agg['a'], key):.2f} | - |")
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写入 {args.out}（{len(prompts)} 条，{int(time.time())}）")


if __name__ == "__main__":
    main()
