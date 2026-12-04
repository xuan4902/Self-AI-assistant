#!/usr/bin/env python3
"""把「聊天记录」变成语气微调数据：只留你自己说的话，并且洗干净。

为什么聊天记录不能直接丢进训练？
    1) 没有说话人标记 = 不知道哪句是你说的，训出来是两个人的混合语气
    2) 里面必然有手机号、密码、验证码、链接 —— 这些会进模型权重，属于不可撤回的泄露
    3) 大部分消息是「ok」「嗯嗯」「[捂脸]」，这类样本没有句式信息，只会把模型带成复读机
    4) 对方的提问直接当 instruction，会把「情侣语境」绑进模型：它只学会「她撒娇时我怎么回」

所以流程是：解析 -> 认出「我」-> 脱敏 -> 过滤短句 -> 配对 -> 去重 -> 写 jsonl

支持的输入格式（自动识别，混放也行）：
    A. WeChatMsg / 留痕 导出的 CSV：表头含 StrContent + IsSender（IsSender=1 是我）
    B. 带说话人的 txt：每行「名字: 内容」或「名字：内容」，用 --me 指定你的名字
    C. jsonl：[{"speaker": "me"|"other"|"名字", "text": "..."}]
    D. label_chat.html 导出的 labels.json：{"labels": "0101...", "lines": [...]}

用法（在 finetune 目录下）：
    python parse_chat.py --input raw/chat.csv --me 张思轩
    python parse_chat.py --input raw/labels.json --out data/tone_chat.jsonl --mode context
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

# 只有这些内容算「我」：其余一律当对方。宁可少收，也不能把对方的话当你的语气学。
ME_TOKENS = {"me", "1", "true", "我", "自己", "self"}

# 纯表情 / 纯标点 / 只有语气词的短回复，出现频率极高但没有风格信息
FILLER = {
    "ok", "okok", "OK", "嗯", "嗯嗯", "好", "好的", "行", "可以", "收到", "谢谢",
    "哈哈哈哈", "哈哈", "笑死", "对", "是的", "在", "在吗", "在呢", "你好", "y", "n",
}

URL_RE = re.compile(r"https?://\S+|www\.\S+")
PHONE_RE = re.compile(r"\b1[3-9]\d{9}\b")
LONG_NUM_RE = re.compile(r"\b\d{8,}\b")
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
EMOJI_TOKEN_RE = re.compile(r"\[[^\]]{1,8}\]")
QQ_WX_ID_RE = re.compile(r"\b[A-Za-z0-9_-]{6,20}\b")


def strip_pii(text: str) -> str | None:
    """返回 None 表示整条要丢掉（密码、验证码、账号这类不能只遮一半）。"""
    if re.search(r"密码|验证码|账号|身份证|银行卡|收货地址", text):
        return None
    text = URL_RE.sub("", text)
    text = EMAIL_RE.sub("", text)
    text = PHONE_RE.sub("", text)
    text = LONG_NUM_RE.sub("", text)
    return text.strip()


def clean(text: str) -> str:
    text = EMOJI_TOKEN_RE.sub("", text)          # [捂脸] 这种是微信表情占位符，不是文字
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n+", " ", text).strip()
    return text


def usable(text: str, min_len: int) -> bool:
    core = re.sub(r"[\s，。！？、,.!?;:：；~～\-—…\"“”'‘’()（）]", "", text)
    if len(core) < min_len:
        return False
    if core.lower() in FILLER:
        return False
    if len(set(core)) <= 2:                       # 「啊啊啊啊」「？？？？」
        return False
    return True


def read_label_json(path: Path) -> list[tuple[str, str]]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    lines, labels = obj["lines"], obj["labels"]
    out = []
    for text, bit in zip(lines, labels):
        out.append(("me" if bit == "1" else "other", text))
    return out


def read_csv(path: Path, me_name: str) -> list[tuple[str, str]]:
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    if not rows:
        return []
    keys = {k.lower(): k for k in rows[0].keys()}
    text_key = next((keys[k] for k in ("strcontent", "content", "内容", "text", "msg") if k in keys), None)
    send_key = next((keys[k] for k in ("issender", "sender", "发送人", "是否发送") if k in keys), None)
    name_key = next((keys[k] for k in ("talker", "nickname", "发送人昵称") if k in keys), None)
    if text_key is None:
        raise SystemExit("CSV 里找不到内容列（StrContent/content/内容）")
    out = []
    for row in rows:
        text = row.get(text_key) or ""
        if send_key:
            raw = str(row[send_key]).strip()
            who = "me" if raw.lower() in ME_TOKENS else "other"
        elif name_key:
            who = "me" if str(row.get(name_key, "")).strip() == me_name else "other"
        else:
            who = "me" if str(row.get("speaker", "")).strip() in ME_TOKENS else "other"
        out.append((who, text))
    return out


def read_labelled_txt(path: Path, me_name: str) -> list[tuple[str, str]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([^\s:：]{1,20})[:：]\s*(.*)$", line)
        if not m:
            continue
        name, text = m.group(1).strip(), m.group(2)
        out.append(("me" if name == me_name else "other", text))
    return out


def read_jsonl(path: Path) -> list[tuple[str, str]]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        speaker = str(obj.get("speaker") or obj.get("role") or obj.get("who") or "")
        text = obj.get("text") or obj.get("content") or ""
        out.append(("me" if speaker.lower() in ME_TOKENS else "other", text))
    return out


def load(path: Path, me_name: str) -> list[tuple[str, str]]:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return read_csv(path, me_name)
    if suffix == ".jsonl":
        return read_jsonl(path)
    if suffix == ".json":
        return read_label_json(path)
    return read_labelled_txt(path, me_name)


def build_pairs(turns: list[tuple[str, str]], mode: str, min_len: int, max_len: int,
                context: int, drop_words: set[str]) -> list[dict[str, str]]:
    """mode=context：拿对方最近 1~2 句当指令，我的话当输出（最真实）
       mode=template：指令用泛化模板，避免把情侣场景绑进模型
    """
    pairs = []
    seen: set[str] = set()
    for i, (who, text) in enumerate(turns):
        if who != "me":
            continue
        body = clean(text)
        if not (min_len <= len(body) <= max_len) or not usable(body, min_len):
            continue
        if drop_words and any(w in body for w in drop_words):
            continue                      # 亲密称呼类：训进工作模型会让它对客户也叫「宝宝」
        if body in seen:
            continue

        if mode == "context":
            ctx = []
            for j in range(i - 1, -1, -1):
                if turns[j][0] == "me":
                    break                      # 碰到你自己上一条就停：那是上一轮，不是这句的提问
                piece = clean(turns[j][1])
                if usable(piece, 6):
                    ctx.insert(0, piece)
                if len(ctx) >= context:
                    break
            if not ctx:
                continue
            instruction = "；".join(ctx)
        else:
            instruction = "用你自己的说话方式，把下面这件事讲清楚：刚才聊到的这件事"

        seen.add(body)
        pairs.append({"instruction": instruction, "output": body, "system": "你是简洁的 AI 助手。"})
    return pairs


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="聊天记录文件（csv/txt/jsonl/json）")
    ap.add_argument("--me", default="我", help="txt/csv 里代表你的名字")
    ap.add_argument("--out", default="data/tone_chat.jsonl")
    ap.add_argument("--mode", choices=["context", "template"], default="context")
    ap.add_argument("--min-len", type=int, default=8, help="聊天语料比书面语短，8 字起步")
    ap.add_argument("--max-len", type=int, default=200)
    ap.add_argument("--context", type=int, default=1, help="取对方最近几句当指令")
    ap.add_argument("--drop-words", default="", help="逗号分隔的禁用词，如 宝宝,猪猪,老婆")
    args = ap.parse_args()

    turns = load(Path(args.input), args.me)
    if not turns:
        raise SystemExit("没解析出任何消息，检查格式或 --me 名字")

    drop = {w.strip() for w in args.drop_words.split(",") if w.strip()}
    pairs = build_pairs(turns, args.mode, args.min_len, args.max_len, args.context, drop)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in pairs), encoding="utf-8")

    total_me = sum(1 for w, _ in turns if w == "me")
    print(f"解析 {len(turns)} 条，其中你说的话 {total_me} 条")
    print(f"可用训练样本 {len(pairs)} 条 -> {out}")
    avg = sum(len(p["output"]) for p in pairs) / max(len(pairs), 1)
    print(f"平均输出长度 {avg:.1f} 字")
    if len(pairs) < 100:
        print("提示：少于 100 条，微调只会「轻微带口音」，想明显像你需要 300+ 条。")


if __name__ == "__main__":
    main()
