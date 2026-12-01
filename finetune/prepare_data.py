#!/usr/bin/env python3
"""把「你本人写的文本」加工成 LLaMA-Factory 可直接训练的 SFT 数据（语气/文风微调专用）。


============================ 先看懂「为什么」 ============================

【为什么不是一问一答，而是风格迁移？】
最容易想到的做法是：把「我问 AI、AI 答我」的聊天记录直接喂进去。但这种数据的映射是
「某个具体问题 -> 某段具体答案」，模型只学会了背那几百个问题，换个问法就不会了。
语气微调真正要学的是一个函数：同一个意思，用「我的说法」讲出来。
所以这里构造的是：
    instruction = 原话的中性书面版（AI 改写，或用模板指令）
    output      = 你的原话
训练时模型看到的永远是「中性表达 -> 我的风格表达」，这个映射可以迁移到任何新问题上：
用户提问本身是中性表达，模型输出就会带上你的句式、节奏和口头禅。

【为什么 instruction 要用 LLM 改写，而不是随便写个问题？】
因为 instruction 必须和 output「讲同一件事」，模型才能对比出「差别只在说法」。
如果 instruction 是「帮我看看方案有没有坑」，output 是「62 张表字段命名乱」，
模型学到的就是「看到这句话就输出这段内容」——又退化成背诵。
中性改写让 instruction 和 output 语义等价，只是去掉了你的口吻，这才是干净的监督信号。

【四个阶段，顺序不能反】
    1) 读：按段落切，一段话 = 一个语气样本
    2) 洗：去链接/代码/表格/模板，按长度过滤（脏数据比没数据更伤模型）
    3) 去重：重复样本会让模型过度拟合那几句话，而且浪费训练步数
    4) 配对：生成 instruction，切出验证集，写 LLaMA-Factory 能认的注册文件

【关键数字的来历】（后面代码里都标了原因）
    min_len=20     短于 20 字基本没有态度和句式，学不到东西
    max_len=400    长于 400 字在 cutoff_len=1024 下容易一起被截断，且会把模型带成「长文模板」
    dedupe 0.9     相似度 90% 以上视为同一条（同一句话换个标点、改两个词）
    eval 5%        验证集只用来判断过拟合，不需要多；少于 30 条时干脆不切

【只依赖标准库】
训练环境（conda toneft）里还没装依赖时，这个脚本用系统 Python 也能先跑通数据处理，
避免「环境没配好就卡在第一步」。


用法（在 finetune 目录下）：
    1) 把语料丢进 raw/（.txt/.md/.jsonl 随便混放，.docx 需 pip install python-docx）
    2) python prepare_data.py                       # 零成本模式，模板指令
       python prepare_data.py --neutralize --api-key-env LLM_API_KEY \
              --api-url https://open.bigmodel.cn/api/paas/v4/chat/completions --model glm-4.7-flash
    3) 产出 data/tone_train.jsonl、data/tone_eval.jsonl、data/dataset_info.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path

# 训练数据里的 system 必须和「线上推理时」传的 system 一模一样。
# 项目里 agent_service.py 最终回答用的就是 "你是简洁的 AI 助手。\n用户偏好：…"，
# 如果训练时给一套人设、推理时给另一套，模型行为会漂移，语气也会被 system 覆盖掉。
# 想更贴项目，可以改成 "你是简洁的 AI 助手。" 这一行的完整前缀版本。
SYSTEM_PROMPT = "你是简洁的 AI 助手。"

# 改写用的 system。三个约束很关键：
#   1) 「保留全部事实」——否则 AI 会把你的观点偷换成它的，监督信号就错了
#   2) 「不要扩写」——扩写后 output 反而比 instruction 长，模型会学成「越说越多」
#   3) 「只输出正文」——很多模型爱加「好的，改写如下：」，会污染 instruction
NEUTRAL_SYSTEM = (
    "你是文本编辑。把用户给的一段话改写为中性、书面、客观的表达："
    "保留全部事实、观点和信息量，去掉口头禅、语气词、情绪词、个人称呼和玩笑，"
    "不要扩写，不要补充新内容，不要解释你在做什么，只输出改写后的正文。"
)

# 兜底指令（不调用 API 时用）。注意这些模板故意「不带具体语义」：
# 一旦写成像「请介绍一下 RAG」这种具体问题，模型会把「问题 -> 答案」背下来，
# 而不是学「中性表达 -> 我的说法」。{topic} 是占位符，用原话里的一个短语填。
TEMPLATES = [
    "随便说两句，说说你现在的想法。",
    "这个事你怎么看？说人话就行。",
    "如果有人这么问你，你会怎么回：{topic}？",
    "把下面这件事用你自己的话说一遍：{topic}。",
    "帮我用日常口气讲清楚：{topic}。",
    "这事我有点拿不准，你直接给个说法。",
    "简单点说，别绕。",
    "用你平时说话的方式解释一下：{topic}。",
    "这周的事情给我捋一捋，用你自己的口吻。",
    "我要跟同事讲这个，你帮我组织下语言：{topic}。",
    "把这段话改得像是我说的：{topic}。",
    "不用客套，直接说结论。",
    "遇到这种情况，你第一反应是什么？",
    "给我一个不端着的回答：{topic}。",
    "你平时怎么跟人解释这种东西？",
]

# 下面四个正则都是「清洗用」的，各自对应一类会把模型带偏的内容：
# 代码：模型会去学缩进和符号，而不是学你怎么说话，纯占 token
CODE_HINT = re.compile(r"(```|\bdef \b|\bclass \b|\bimport \b|</?[a-zA-Z]+>|SELECT \s|curl \s|npm \s|git \s)")
# 链接：ChatGPT 风格的「参考链接」会教模型在回答末尾堆 URL
URL_RE = re.compile(r"(https?://\S+|www\.\S+)")
SPACE_RE = re.compile(r"\s+")
# 标点集合。norm_key 会把它全部删掉，用来判断「两句话是不是同一句」
PUNCT_RE = re.compile(r"[\s，。！？、,.!?;:：；\"“”'‘’()（）\[\]【】<>《》\-—_…~`]")
# markdown 记号：### 标题、> 引用、- 列表、1. 编号。这些是排版不是语气，去掉
MD_MARKS = re.compile(r"^(#{1,6}\s+|>\s+|\-\s+|\*\s+|\d+\.\s+)")


def read_blocks(path: Path) -> list[str]:
    """读一个文件，返回「段落」列表。

    为什么按空行切，而不是按行切？
       一行往往只是半句话（聊天记录换行很随意），按行切会切碎语气；
       而一个空行基本等于「一段完整的表达」，正是你要学的粒度。
    """
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        # errors="ignore"：聊天导出里常有 emoji 变体、不可见字符，遇错直接跳过比整份读失败好
        text = path.read_text(encoding="utf-8", errors="ignore")
        return [b for b in re.split(r"\n\s*\n", text) if b.strip()]
    if suffix == ".jsonl":
        # 兼容各种导出格式：不同工具把正文塞在不同字段名里，挨个试
        blocks = []
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue                      # 坏行跳过，不影响整份文件
            for key in ("output", "text", "content", "answer", "response"):
                if isinstance(obj.get(key), str) and obj[key].strip():
                    blocks.append(obj[key])
                    break
        return blocks
    if suffix == ".docx":
        # 周报、心得常是 docx；没装 python-docx 时只警告，不中断整个流程
        try:
            import docx  # type: ignore
        except ImportError:
            print(f"[跳过] {path.name}: 需要先 pip install python-docx", file=sys.stderr)
            return []
        return [p.text for p in docx.Document(str(path)).paragraphs if p.text.strip()]
    print(f"[跳过] 不支持的类型：{path.name}", file=sys.stderr)
    return []


def clean(text: str) -> str:
    """去掉链接、代码、表格、markdown 记号，压平空白。

    判断标准只有一个：这条内容里有没有「我的语气」。
    代码块、表格、URL 里没有，而且是 token 大户（1024 长度里它们能吃掉一半），
    所以宁可误删，也不让它们混进训练集。
    """
    lines = []
    for raw in text.splitlines():
        line = MD_MARKS.sub("", raw.strip())          # 先剥掉 ### / - / 1. 这类前缀
        if not line or "|" in line and line.count("|") >= 2:
            continue                                   # 整行空，或明显是 markdown 表格
        if line.startswith("```") or CODE_HINT.search(line):
            continue                                   # 代码行，含关键词即判定
        lines.append(line)
    joined = "\n".join(lines)
    joined = URL_RE.sub("", joined)                    # 链接整段删掉，不留空壳
    joined = joined.replace("\u200b", "").replace("\ufeff", "")   # 零宽空格/BOM，常导致重复判定失效
    joined = re.sub(r"\n{2,}", "\n", joined)
    joined = SPACE_RE.sub(" ", joined).strip(" \t\n")  # 压平：多余空格和换行对语气没意义，还占长度
    return joined


def norm_key(text: str) -> str:
    """归一化：去掉所有标点和大小写，只留「字」。

    用途是去重。同一句话换个句号、加个空格，md5 就完全不同，
    但它们在语义上是同一条样本，留着只会让模型反复背这一句。
    """
    return PUNCT_RE.sub("", text).lower()


def is_good(text: str, min_len: int, max_len: int) -> bool:
    """长度 + 有效性过滤，三条判断都有具体理由。"""
    # 太短（"好的""收到"）没有句式可学；太长会被 cutoff_len=1024 截断，
    # 而且长文会把模型带成「每次都要写一大段」的模板腔
    if not (min_len <= len(text) <= max_len):
        return False
    # 不同字符少于 8 个 = "哈哈哈哈哈哈" / 乱码 / 重复刷屏，学不到东西
    if len(set(text)) < 8:
        return False
    # 60 字以上却一个逗号句号都没有：多半是粘贴的英文长句、日志、URL 碎片
    if text.count("，") + text.count("。") == 0 and len(text) > 60:
        return False
    return True


def dedupe(items: list[str], threshold: float = 0.9) -> tuple[list[str], int]:
    """两级去重：先精确（归一化 md5），再近似（相似度 > 0.9）。

    为什么不用「两两全比」？3000 条 × 3000 条 = 900 万次比较，
    SequenceMatcher 是纯 Python，跑一次要十几分钟。
    这里按「归一化后长度 // 20」分桶：只有长度接近的句子才可能高度相似，
    每桶内比较，复杂度降到接近线性，代价是跨长度桶的近似重复抓不到（可接受）。
    """
    seen_hash, kept, buckets = set(), [], {}
    dropped = 0
    for text in items:
        key = norm_key(text)
        if not key:
            continue
        digest = hashlib.md5(key.encode()).hexdigest()
        if digest in seen_hash:                    # 完全一样（含标点差异），直接丢
            dropped += 1
            continue
        bucket = buckets.setdefault(len(key) // 20, [])
        # quick_ratio 是「字符集合」级别的上界估算，很便宜；只有它过线才做精确 ratio，
        # 这样 95% 的候选一次廉价判断就被排除
        if any(SequenceMatcher(None, key, other).quick_ratio() > threshold
               and SequenceMatcher(None, key, other).ratio() > threshold for other in bucket):
            dropped += 1
            continue
        seen_hash.add(digest)
        bucket.append(key)
        kept.append(text)
    return kept, dropped


def topic_of(text: str, limit: int = 16) -> str:
    """从原话里抽一个短语，填进模板的 {topic} 占位符。

    踩过的坑：直接取第一句，会得到「兄弟，」这种纯语气词，填进去变成
    「把这段话改得像是我说的：兄弟。」——指令直接废掉。
    所以取前三句里最长的，再去掉「说真的/说白了/兄弟/我先说结论」这类开场词。
    """
    clauses = [c.strip() for c in re.split(r"[，。！？；,.!?;]", text) if c.strip()]
    if not clauses:
        return text[:limit]
    best = max(clauses[:3], key=len)
    best = re.sub(r"^(说真的|说白了|兄弟|我跟你说|其实|首先|先说结论|我看了下|这个)[，,]?", "", best)
    return (best[:limit] + "…") if len(best) > limit else best


class Neutralizer:
    """调用 OpenAI 兼容接口，把原话改写成中性书面版，作为 instruction。"""

    def __init__(self, api_url: str, api_key: str, model: str, cache_path: Path, timeout: int = 60):
        self.api_url, self.api_key, self.model = api_url, api_key, model
        self.cache_path = cache_path
        self.timeout = timeout
        self.cache: dict[str, str] = {}
        # 缓存是刚需：1000 条改写要花几分钟和一点钱，中途断网/改参数重跑时，
        # 有缓存就不用从头再来，也不会因为两次改写结果不同导致数据集不一致
        if cache_path.exists():
            try:
                self.cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.cache = {}

    def _call(self, text: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": NEUTRAL_SYSTEM},
                {"role": "user", "content": text},
            ],
            # temperature 0.3：这一步是「改写」不是「创作」，
            # 温度高了会引入新内容，instruction 和 output 语义就不等价了
            "temperature": 0.3,
        }
        request = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()

    def rewrite(self, text: str, retries: int = 3) -> str:
        digest = hashlib.md5(text.encode()).hexdigest()
        if digest in self.cache:
            return self.cache[digest]
        for attempt in range(retries):
            try:
                result = self._call(text)
                break
            except (urllib.error.URLError, KeyError, TimeoutError) as exc:
                # 重试 3 次，退避 1.5s / 3s；仍失败就返回空串，
                # 让 build() 自动回退到模板指令——单条失败不能拖垮整批数据
                if attempt == retries - 1:
                    print(f"[警告] 改写失败，回退模板指令：{exc}", file=sys.stderr)
                    return ""
                import time as _t
                _t.sleep(1.5 * (attempt + 1))
        result = re.sub(r"^(改写|输出|答：|回答：)", "", result).strip()   # 去掉模型爱加的前缀
        # 长度超过原文 2.5 倍 = 模型开始扩写/解释，这种样本会把「话变多」也学进去，直接弃用
        if not result or len(result) > len(text) * 2.5:
            return ""
        self.cache[digest] = result
        return result

    def flush(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")


def build(blocks, args, neutralizer) -> list[dict]:
    """把每条原话配一条 instruction，拼成 alpaca 三列结构。

    input 字段为什么留空？
        LLaMA-Factory 的 alpaca 格式是 instruction / input / output，
        input 原本用于「指令里需要附加的材料」。我们的 instruction 已经包含全部内容，
        input 留空最干净；如果硬塞原文，模型会把它当成「要复述的材料」。
    """
    rows = []
    for text in blocks:
        neutral = neutralizer.rewrite(text) if neutralizer else ""
        if neutral:
            instruction, extra_input = neutral, ""
        else:
            # 用 md5 当随机种子而不是 random：同一条语料每次重跑都配同一个模板，
            # 数据集可复现，方便对比「改了什么导致效果变化」
            seed = int(hashlib.md5(text.encode()).hexdigest()[:8], 16)
            template = TEMPLATES[seed % len(TEMPLATES)]
            instruction, extra_input = template.format(topic=topic_of(text)), ""
        rows.append({
            "system": args.system,        # 推理时也传这句，训练/推理必须一致
            "instruction": instruction,
            "input": extra_input,
            "output": text,               # 原话，一个字都不改，这是监督信号的本体
        })
    return rows


def split_rows(rows: list[dict], eval_ratio: float, min_eval: int = 10) -> tuple[list[dict], list[dict]]:
    """切训练集 / 验证集。

    为什么按 md5 排序切，而不是 random.shuffle？
        固定种子也能复现，但排序法更彻底：语料增删后，已有样本的归属基本不变，
        验证集不会「这次在这、下次在那」，多次实验的 eval_loss 才可比。
    少于 30 条直接不切：几条验证样本算出来的 loss 波动极大，没有判断价值。
    """
    if len(rows) < 30:
        return rows, []
    scored = sorted(rows, key=lambda r: hashlib.md5(r["output"].encode()).hexdigest())
    n_eval = max(min_eval, int(len(rows) * eval_ratio))
    return scored[n_eval:], scored[:n_eval]


def load_api_key(env_name: str, env_file: Path | None) -> str:
    """优先环境变量，其次从项目 .env 里读同名键。

    这样你不用把 key 硬编码进脚本，也不会因为忘了 export 而反复报错。
    """
    if os.environ.get(env_name):
        return os.environ[env_name]
    if env_file and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and line.split("=", 1)[0].strip() == env_name:
                return line.split("=", 1)[1].strip()
    return ""


def main() -> int:
    # 参数默认值就是「8GB 4060 + 1000 条语料」场景下的推荐值，一般不用改
    parser = argparse.ArgumentParser(description="生成本人语气 SFT 数据集")
    parser.add_argument("--raw-dir", default="raw")
    parser.add_argument("--out-dir", default="data")
    parser.add_argument("--dataset-name", default="tone_style")   # 要和训练 yaml 的 dataset 字段一致
    parser.add_argument("--min-len", type=int, default=20)
    parser.add_argument("--max-len", type=int, default=400)
    parser.add_argument("--eval-ratio", type=float, default=0.05)
    # 上限 3000：超过之后在 8GB 上训练时间翻倍、收益递减，而且更容易过拟合
    parser.add_argument("--max-samples", type=int, default=3000)
    parser.add_argument("--system", default=SYSTEM_PROMPT)
    parser.add_argument("--neutralize", action="store_true", help="调用 LLM 把原话改写成中性版作指令")
    parser.add_argument("--api-url", default=os.environ.get("LLM_API_URL", ""))
    parser.add_argument("--api-key-env", default="LLM_API_KEY")
    parser.add_argument("--env-file", default="", help="例如 ../.env")
    parser.add_argument("--model", default="glm-4.7-flash")       # 改写用快模型就够，别用贵的
    parser.add_argument("--seed", type=int, default=42)           # 预留，当前流程是确定性的
    args = parser.parse_args()

    raw_dir = Path(args.raw_dir)
    if not raw_dir.exists():
        print(f"找不到语料目录：{raw_dir.resolve()}", file=sys.stderr)
        return 1

    # 1) 读取：递归扫 raw/，跳过隐藏文件（.DS_Store 之类的会读成乱码）
    blocks: list[str] = []
    files = sorted(p for p in raw_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    for path in files:
        if path.suffix.lower() in {".txt", ".md", ".jsonl", ".docx"}:
            blocks.extend(read_blocks(path))
    print(f"[1/4] 读取 {len(files)} 个文件，得到 {len(blocks)} 个原始段落")

    # 2) 清洗 + 过滤：先 clean 再判长度。
    #    顺序很重要——如果先判长度再 clean，一段「正文 + 大段代码」会因为总长合格而漏进训练集
    cleaned = [clean(b) for b in blocks]
    cleaned = [c for c in cleaned if is_good(c, args.min_len, args.max_len)]
    print(f"[2/4] 清洗后保留 {len(cleaned)} 条（长度 {args.min_len}~{args.max_len} 字）")

    # 3) 去重 + 截断
    kept, dropped = dedupe(cleaned)
    print(f"[3/4] 去重后 {len(kept)} 条，丢弃 {dropped} 条近似重复")
    if args.max_samples and len(kept) > args.max_samples:
        kept = kept[: args.max_samples]
        print(f"      截断到 {args.max_samples} 条")

    # 4) 构造指令对。key 缺失时直接中断，而不是悄悄回退模板——
    #    否则你会以为在用 AI 改写，实际拿到的是效果差一档的模板数据，白跑一轮训练
    neutralizer = None
    if args.neutralize:
        key = load_api_key(args.api_key_env, Path(args.env_file) if args.env_file else None)
        if not key:
            print(f"[中断] 未找到 {args.api_key_env}，请设置环境变量或在 .env 里配置", file=sys.stderr)
            return 1
        neutralizer = Neutralizer(args.api_url, key, args.model, Path(args.out_dir) / ".neutral_cache.json")
        print(f"[4/4] 正在用 {args.model} 改写指令（首次会慢，之后走缓存）……")
    else:
        print("[4/4] 使用模板指令（零成本模式）")

    rows = build(kept, args, neutralizer)
    if neutralizer:
        neutralizer.flush()      # 全部改写跑完才落盘，避免中途打断留下半套缓存

    train_rows, eval_rows = split_rows(rows, args.eval_ratio)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # ensure_ascii=False：中文直接写进文件，不转成 \uXXXX，方便你肉眼抽查数据质量
    for name, data in (("tone_train.jsonl", train_rows), ("tone_eval.jsonl", eval_rows)):
        with (out_dir / name).open("w", encoding="utf-8") as handle:
            for row in data:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    # dataset_info.json 是 LLaMA-Factory 的「数据注册表」。
    # 它不认识你的字段名，所以这里做一次列映射：
    #   prompt   <- instruction（指令列）
    #   query    <- input（附加材料列）
    #   response <- output（要学的目标）
    #   system   <- system（人设）
    # 名字必须和训练 yaml 里的 dataset: tone_style 对上，否则会报 Unknown dataset
    dataset_info = {
        args.dataset_name: {
            "file_name": "tone_train.jsonl",
            "columns": {"prompt": "instruction", "query": "input", "response": "output", "system": "system"},
        }
    }
    (out_dir / "dataset_info.json").write_text(json.dumps(dataset_info, ensure_ascii=False, indent=2), encoding="utf-8")

    avg_len = sum(len(r["output"]) for r in rows) / max(len(rows), 1)
    print("\n=== 产出 ===")
    print(f"训练集：{out_dir / 'tone_train.jsonl'}  {len(train_rows)} 条")
    print(f"验证集：{out_dir / 'tone_eval.jsonl'}  {len(eval_rows)} 条")
    print(f"平均回复长度：{avg_len:.0f} 字")
    if rows:
        print("\n样例：")
        print(json.dumps(rows[0], ensure_ascii=False, indent=2))
    # 200 条是经验下限：低于这个量级，模型更倾向于「保持基座原样」，
    # 因为你给的监督信号还不足以压过预训练分布，训完会发现几乎没变化
    if len(rows) < 200:
        print("\n[提醒] 样本少于 200 条，语气大概率学不稳，建议补到 500~1500 条。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
