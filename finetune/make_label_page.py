#!/usr/bin/env python3
"""生成一个点选页面：把「没有说话人标记」的聊天记录，人工标出哪几条是你说的。

为什么需要它？
    微信导出的纯文本只保留内容、不保留「谁发的」，而语气微调必须只要你说的话。
    让模型自己猜发言人准确率不可控，人工点一遍是最便宜可靠的办法。

设计上的两个取舍：
    1) 只展示「够长、值得用的消息」（去掉表情后 >= 7 字），其余默认归对方。
       1617 条里真正有句式信息的只有一两百条，全标是浪费你的时间。
    2) 每条上方带两行原始上下文，方便你判断这句到底是不是自己说的。

用法：
    python make_label_page.py --input raw/chat.txt --out label_chat.html
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

EMOJI_TOKEN_RE = re.compile(r"\[[^\]]{1,8}\]")
URL_RE = re.compile(r"https?://\S+")


def visible_len(text: str) -> int:
    return len(URL_RE.sub("", EMOJI_TOKEN_RE.sub("", text)).strip())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", default="label_chat.html")
    ap.add_argument("--min-len", type=int, default=7)
    args = ap.parse_args()

    raw = Path(args.input).read_text(encoding="utf-8").splitlines()
    lines = [l for l in raw]
    total = len(lines)
    items = []
    for i, text in enumerate(lines):
        if visible_len(text) < args.min_len:
            continue
        items.append({
            "i": i,
            "t": text,
            "c": [lines[i - 1] if i >= 1 else "", lines[i - 2] if i >= 2 else ""],
        })

    payload = json.dumps({"source": args.input, "total": total, "lines": lines, "items": items},
                         ensure_ascii=False)

    html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>标出「我」说的话</title>
<style>
  :root{--bg:#0f1115;--card:#181b22;--me:#1f8f5f;--dim:#7b8494;--line:#2a2f3a}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:#e6e9ef;font:15px/1.6 -apple-system,"Microsoft YaHei",sans-serif}
  header{position:sticky;top:0;z-index:9;background:#12141a;border-bottom:1px solid var(--line);padding:10px 16px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
  header b{font-size:15px}
  .stat{color:var(--dim);font-size:13px}
  .stat em{color:#6ee7a8;font-style:normal;font-weight:700}
  button{background:#232936;color:#e6e9ef;border:1px solid #333c4d;border-radius:8px;padding:7px 12px;cursor:pointer;font-size:13px}
  button:hover{background:#2b3343}
  button.primary{background:#1f8f5f;border-color:#27a771}
  main{max-width:900px;margin:0 auto;padding:14px 16px 120px}
  .card{border:1px solid var(--line);border-radius:10px;padding:8px 12px;margin:8px 0;cursor:pointer;background:var(--card);transition:.12s}
  .card:hover{border-color:#3d485c}
  .card .ctx{color:#5f6875;font-size:12.5px;line-height:1.45;margin-bottom:4px}
  .card .txt{font-size:15px}
  .card .idx{color:#4b5364;font-size:12px;margin-right:6px}
  .card.on{background:#12261c;border-color:#1f8f5f}
  .card.on .txt{color:#8ff0bd}
  .card.on::after{content:"  ← 我发的";color:#27a771;font-size:12px}
  footer{position:fixed;bottom:0;left:0;right:0;background:#12141a;border-top:1px solid var(--line);padding:10px 16px;display:flex;gap:12px;align-items:center;justify-content:center}
  .hint{color:var(--dim);font-size:12.5px;padding:6px 16px}
  textarea{width:100%;height:90px;background:#0b0d12;color:#9aa3b2;border:1px solid var(--line);border-radius:8px;font-size:12px;padding:8px;display:none}
</style></head><body>
<header>
  <b>标出「我」说的话</b>
  <span class="stat">候选 <span id="n"></span> 条 · 已标 <em id="on">0</em></span>
  <button id="all">全部设为对方</button>
  <button id="exp" class="primary">导出 labels.json</button>
</header>
<div class="hint">点一下卡片 = 这条是我说的（变绿再点取消）。没点的都当对方发的，不影响结果。标完点右上「导出」。</div>
</header>
<main id="list"></main>
<textarea id="dump"></textarea>
<footer><span class="stat">进度会自动存在浏览器里，关了页面也不丢</span></footer>
<script>
const DATA = __PAYLOAD__;
const KEY = "chatlabel_v1";
let state = JSON.parse(localStorage.getItem(KEY) || "{}");
const list = document.getElementById("list");
document.getElementById("n").textContent = DATA.items.length;

function render(){
  list.innerHTML = "";
  let on = 0;
  for (const it of DATA.items){
    const d = document.createElement("div");
    d.className = "card" + (state[it.i] ? " on" : "");
    const ctx = it.c.filter(Boolean).reverse().map(x=>`<div class="ctx">${esc(x.slice(0,60))}</div>`).join("");
    d.innerHTML = ctx + `<div class="txt"><span class="idx">#${it.i+1}</span>${esc(it.t)}</div>`;
    d.onclick = () => {
      if (state[it.i]) delete state[it.i]; else state[it.i] = 1;
      localStorage.setItem(KEY, JSON.stringify(state));
      d.classList.toggle("on");
      document.getElementById("on").textContent = Object.keys(state).length;
    };
    if (state[it.i]) on++;
    list.appendChild(d);
  }
  document.getElementById("on").textContent = on;
}
function esc(s){return s.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));}
document.getElementById("all").onclick = () => { state = {}; localStorage.setItem(KEY,"{}"); render(); };
document.getElementById("exp").onclick = () => {
  const bits = Array(DATA.total).fill("0");
  for (const k of Object.keys(state)) bits[Number(k)] = "1";
  const out = JSON.stringify({source: DATA.source, total: DATA.total, lines: DATA.lines, labels: bits.join("")});
  const blob = new Blob([out], {type:"application/json"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = "labels.json"; a.click();
};
render();
</script></body></html>"""

    html = html.replace("__PAYLOAD__", payload.replace("</", "<\\/"))
    Path(args.out).write_text(html, encoding="utf-8")

    print(f"候选 {len(items)} / 总 {total} 条 -> {args.out}")


if __name__ == "__main__":
    main()
