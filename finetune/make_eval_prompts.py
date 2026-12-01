"""示例：30 条评测问题（evalset），配合 eval_ab.py 用。

这些问题的写法要贴近项目里真实会出现的提问（提问、要方案、解释、汇报、吐槽），
不要用「请介绍一下你自己」这种，测不出语气。
"""

import json
from pathlib import Path

PROMPTS = [
    "在吗，问你个事",
    "帮我看看这个方案有没有坑：把 62 张业务表一次性做成本体",
    "这周我在做数据治理，帮我写个进度汇报",
    "我 4060 8G 显存，能微调多大的模型？",
    "为什么我训练的时候显存一直爆？",
    "客户又改需求了，烦死了",
    "给我讲讲 RAG 和微调到底该选哪个",
    "领导问我项目进展，我该怎么说",
    "这段代码报 CUDA out of memory，怎么办",
    "我今天有点累，说点轻松的",
    "怎么判断一个模型是不是过拟合了",
    "帮我理一下，明天要跟三个人对齐需求，先后顺序怎么排",
    "微调的 rank 设多少合适",
    "同事说我的方案太理想化，你怎么看",
    "给我解释一下什么是 QLoRA，别用术语堆我",
    "我在纠结考研还是工作，你给个说法",
    "这个报错 DLL load failed，是环境问题吗",
    "帮我改一下这段话，让它别那么客气",
    "你觉得我该先补数据还是先调参",
    "项目要上线了，我现在该做什么",
    "如何让模型说话像我，不要一股 AI 味",
    "有人问我为什么不直接用大模型 API，我怎么回",
    "帮我把这个思路讲给不懂技术的人听",
    "我今天把一个功能搞崩了，怎么跟领导交代",
    "这两个模型选哪个，Qwen3-4B 还是 7B",
    "帮我想个办法，让团队别再堆需求了",
    "为什么我的 loss 一直不降",
    "晚上加班到十点，感觉不值",
    "给我一个能在周末两天做完的计划",
    "这套架构我觉得有问题，你帮我组织下反驳的理由",
]


def main() -> None:
    out = Path("data/eval_prompts.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for prompt in PROMPTS:
            handle.write(json.dumps({"prompt": prompt}, ensure_ascii=False) + "\n")
    print(f"已写入 {out}（{len(PROMPTS)} 条）")


if __name__ == "__main__":
    main()
