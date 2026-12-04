#!/usr/bin/env python3
"""生成「合成语气数据集」：在真实语料攒够之前，先把整条链路跑通。

【先说清楚三件事】
1) 这是合成数据，学出来的不是「你」，是一个「短句、结论先行、口语化」的人设。
   唯一用途：验证「数据格式 -> 训练 -> 出 adapter -> 起服务 -> A/B 对比」这条链没断。
2) 真实语料一到，`prepare_data.py` 会用同名的 tone_train.jsonl / tone_eval.jsonl / dataset_info.json
   覆盖它，训练配置一行都不用改。
3) 每条样本都是「同一件事的两种说法」：
      instruction = 书面、中性的说法（相当于别人问你）
      output      = 口语、短句、结论先行的说法（相当于你回答）
   模型要学的是「怎么说」，不是「说什么」，这个映射才能迁移到新问题。

【为什么不用随机拼句】
随机拼会拼出语法不通、语义不成立的句子，模型学到的就是噪声。
这里每条样本由同一个「事实三元组」渲染两次（书面一次、口语一次），语义必然等价。
三元组的三段有严格约定，写模板时必须遵守，否则立刻出病句：
    t = 主题（名词，如「向量库」）
    d = 已经做过的事（名词短语，如「Milvus 索引重建」）
    p = 卡住的原因（名词短语，如「查询延迟」）
所以 p 绝不能写成「查询延迟还是高」这种句子——一带进「卡在{}」，就成了「卡在查询延迟还是高」的病句。

用法：
    python make_synth_data.py
    python make_synth_data.py --n-train 500
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

SYSTEM = "你是简洁的 AI 助手。"

# 事实三元组（t, d, p）+ 场景标记：第四位 work/study/life 决定它能不能套「长回答」模板
# （「风扇清理我跑完了，能用但不好用」这种搭配是病句，长模板只给工作任务用）
FACTS = [
    ("本体建模", "62 张业务表的字段梳理", "字段命名", "work"),
    ("工业智能体的知识库", "三类设备台账的导入", "字段缺失", "work"),
    ("RAG 召回", "top30 召回的评测", "表格切分", "work"),
    ("向量库", "Milvus 索引重建", "查询延迟", "work"),
    ("图数据库", "Neo4j 关系导入", "关系方向", "work"),
    ("LangGraph 主流程", "规划节点的串通", "工具超时", "work"),
    ("FastAPI 接口", "对话和流式两套接口", "重连处理", "work"),
    ("Vue 列表页", "设备列表的筛选", "分页参数", "work"),
    ("提示词", "三版 prompt 的对比", "解释性废话", "work"),
    ("精排模型", "rerank 的离线评测", "标注量", "work"),
    ("评测集", "30 条问题的构造", "参考答案标准", "work"),
    ("数据清洗", "脏数据的去重规则", "近似重复", "work"),
    ("权限模块", "角色和菜单的映射", "越权校验", "work"),
    ("部署", "Docker 镜像的构建", "内网镜像源", "work"),
    ("日志", "关键链路的埋点", "trace id", "work"),
    ("项目申报书", "技术路线的初稿", "创新点", "work"),
    ("组会汇报", "上周进展的整理", "结果数据", "work"),
    ("竞赛材料", "演示视频的分镜", "脚本广告味", "work"),
    ("简历", "项目经历的改写", "技术名词密度", "work"),
    ("课程作业", "软件工程的文档", "需求范围", "work"),
    ("毕业设计选题", "三个方向的调研", "方向落地性", "work"),
    ("Git", "分支的合并策略", "冲突处理", "work"),
    ("数据库", "慢查询的排查", "索引字段", "work"),
    ("缓存", "Redis 的过期策略", "热点 key", "work"),
    ("接口联调", "前后端字段的对齐", "时间格式", "work"),
    ("数据看板", "评价明细的指标", "指标口径不一", "work"),
    ("流程图", "汇报用的主流程", "节点数量", "work"),
    ("文档", "接口文档的补全", "示例质量", "work"),
    ("测试", "回归用例的整理", "边界用例", "work"),
    ("模型微调", "4bit 的显存测试", "显存余量不足", "work"),
    ("数据集", "语料的去重", "语料重复", "work"),
    ("推理服务", "本地 OpenAI 兼容接口", "流式输出", "work"),
    ("版本管理", "adapter 的命名", "版本区分", "work"),
    ("408 复习", "数据结构的二轮", "树图题速度", "study"),
    ("英语六级", "阅读的精读", "长难句", "study"),
    ("通勤路线", "泰安到济南的班次", "早高峰时间不够", "life"),
    ("自习室座位", "晚间座位的摸底", "座位紧张", "life"),
    ("食堂新窗口", "新窗口的试吃", "排队耗时", "life"),
    ("健身计划", "每周三次的计划", "出勤不稳", "life"),
    ("睡眠记录", "早醒的记录", "凌晨早醒", "life"),
    ("笔记本散热", "风扇的清理", "满载温度", "life"),
    ("双显示器", "扩展屏的分辨率", "缩放比例", "life"),
    ("IDE 配置", "Python 解释器的切换", "虚拟环境激活", "life"),
]

# 验证集专用事实：内容与训练集不重叠，才能测出「学到的是风格」而不是「背下了内容」
EVAL_FACTS = [
    ("周报", "三个进展的整理", "进度偏差", "work"),
    ("需求评审", "产品原型的核对", "字段不一致", "work"),
    ("客户演示", "演示数据的准备", "数据过期", "work"),
    ("代码评审", "同事 PR 的检查", "异常处理", "work"),
    ("上线计划", "灰度时间窗的排布", "回滚方案", "work"),
    ("监控告警", "接口 P99 的观测", "夜间抖动", "work"),
    ("成本", "机器月度费用的核算", "预算偏紧", "work"),
    ("排期", "下迭代任务的拆分", "人力不足", "work"),
    ("数据迁移", "老系统表结构的梳理", "主键对齐", "work"),
    ("培训", "新同事上手材料的整理", "文档过期", "work"),
]

# 口语模板：短句、结论先行、少客套。d 是做过的事，p 是卡点（名词）
ORAL = [
    "{t}这块，{d}做完了，卡在{p}",
    "{t}我这边{d}跑通了，就是{p}还没解决",
    "先说{t}：{d}完事，{p}还没动",
    "{d}搞定了，剩下{p}，得先定个规矩",
    "{t}的问题不在代码，在{p}",
    "{t}先按最简单的来，{d}跑通再说",
    "{d}我能接，{p}得你那边确认",
    "{t}现在就卡在{p}，{d}本身没问题",
    "结论是{t}能做，前提是{p}先理顺",
    "{t}我拆两步：先把{d}收尾，再处理{p}",
    "别绕了，根因是{p}，{d}那部分是对的",
    "{p}这个坑我踩过，{t}这块{d}得重跑",
    "{d}已经好了，{p}我下周找时间看",
    "{t}先别动，等{p}处理完再合",
    "我的判断是{d}先不动，{p}理顺再说",
    "{t}能推，但得先把{p}摁死，{d}可以并行",
]

# 书面模板（instruction）：语义必须与口语版一致，否则模型学到的是「换个话题」而不是「换个说法」
FORMAL = [
    "说明一下{t}目前的进展，以及还存在哪些问题。",
    "把{t}的完成情况和遗留问题讲清楚。",
    "介绍一下{t}做到哪一步了，还有什么坑。",
    "评估一下{t}的现状：已完成的部分和卡点分别是什么。",
    "简单汇报{t}：进展、问题、下一步。",
    "针对{t}，说清楚已经做了什么、卡在哪里。",
]

# 生活/学习类事实用这套：套「完成情况和遗留问题」会像在汇报工作，读起来别扭
FORMAL_LIFE = [
    "说一下{t}现在的情况，做到哪了、卡在哪。",
    "简单讲一下{t}的进展和问题。",
    "汇报一下{t}：已经做了什么、还差什么。",
]

# 少量长样本：防止模型被训成只会回十几个字
LONG_ORAL = [
    "先说结论：{t}能做，但要分两步。先把{d}收个尾，再处理{p}，这一步我一个人定不了。",
    "{t}我建议先停一下。{d}是做完了，但{p}这事不解决，后面全要返工，不如先把这一件事摁死。",
    "{d}我跑完了，能用但不好用，主要卡在{p}。要么改规则要么换方案，我倾向先改规则，成本低。",
    "别一次改太多。{t}现在只盯{p}，{d}先冻结，等这块验证完再放开，不然出问题都不知道哪步带进来的。",
]
LONG_FORMAL = [
    "请完整说明{t}的推进方案：已完成部分、当前阻碍、以及你的建议。",
    "把{t}的结论、依据和后续安排一起讲清楚。",
    "针对{t}给出你的判断，并说明理由和下一步动作。",
    "详细讲一下{t}：做到哪了、卡在哪、你打算怎么推。",
]


def word_hash(text: str) -> int:
    return int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16)


def build(facts) -> list[dict]:
    """渲染 -> 去重。合成数据最容易翻车的地方就是「换个主题、句式一模一样」堆量。"""
    rows: list[dict] = []
    for t, d, p, kind in facts:
        if kind == "work":
            for idx, oral in enumerate(LONG_ORAL):
                rows.append({"instruction": LONG_FORMAL[idx % len(LONG_FORMAL)].format(t=t),
                             "input": "", "output": oral.format(t=t, d=d, p=p), "system": SYSTEM})
        templates = FORMAL if kind == "work" else FORMAL_LIFE
        for idx, oral in enumerate(ORAL):
            rows.append({"instruction": templates[(word_hash(t) + idx) % len(templates)].format(t=t),
                         "input": "", "output": oral.format(t=t, d=d, p=p), "system": SYSTEM})

    seen, kept = set(), []
    for row in rows:
        if row["output"] in seen:
            continue
        seen.add(row["output"])
        kept.append(row)
    return sorted(kept, key=lambda r: word_hash(r["output"]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default="data")
    ap.add_argument("--n-train", type=int, default=320)
    ap.add_argument("--n-eval", type=int, default=40)
    args = ap.parse_args()

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    train = build(FACTS)[: args.n_train]
    heldout = build(EVAL_FACTS)[: args.n_eval]

    for name, data in (("tone_train.jsonl", train), ("tone_eval.jsonl", heldout)):
        (out / name).write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in data),
                                encoding="utf-8")

    prompts = [r["instruction"] for r in heldout[:30]]
    (out / "eval_prompts_synth.jsonl").write_text(
        "\n".join(json.dumps({"prompt": q}, ensure_ascii=False) for q in prompts), encoding="utf-8")

    # 数据注册表：LLaMA-Factory 不认我们的列名，这里做一次映射；名字必须和 yaml 的 dataset 对上
    (out / "dataset_info.json").write_text(json.dumps({
        "tone_style": {
            "file_name": "tone_train.jsonl",
            "columns": {"prompt": "instruction", "query": "input", "response": "output", "system": "system"},
        }
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    (out / "SYNTHETIC.md").write_text(
        "# 这批数据是合成的\n\n"
        "由 `make_synth_data.py` 生成，只用来验证训练链路，不代表你的真实语气。\n\n"
        "换成真实语料：把周报、实习心得、长消息放进 `raw/`，跑 `prepare_data.py`，\n"
        "它会覆盖同名文件，训练配置不用改。\n", encoding="utf-8")

    lens = [len(r["output"]) for r in train]
    print(f"训练集 {len(train)} 条 | 验证集 {len(heldout)} 条 | 评测题 {len(prompts)} 条")
    print(f"输出长度 最短 {min(lens)} / 平均 {sum(lens)/len(lens):.0f} / 最长 {max(lens)} 字\n")
    for row in train[:7]:
        print(f"问：{row['instruction']}\n答：{row['output']}\n")


if __name__ == "__main__":
    main()
