"""把 HuggingFace 中文 embedding 模型导出为 ONNX，供容器内 onnxruntime 推理。

用法：
    python scripts/export_bge_onnx.py --source .models/bge-small-zh-src --output .models/bge-small-zh-v1.5

模型来源（ModelScope，国内可直连）：
    https://modelscope.cn/models/BAAI/bge-small-zh-v1.5
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import onnx
import torch
from transformers import AutoModel, AutoTokenizer


def export(source: Path, output: Path, opset: int = 17) -> None:
    """导出带动态 batch/seq 维度的 ONNX，并用余弦相似度做一致性校验。"""
    tokenizer = AutoTokenizer.from_pretrained(str(source))
    model = AutoModel.from_pretrained(str(source)).eval()
    encoded = tokenizer(["小米 MiMo 大模型", "向量检索与语义召回"], padding=True, truncation=True, max_length=128, return_tensors="pt")
    with torch.no_grad():
        reference = model(**encoded).last_hidden_state[:, 0, :].numpy()
    reference = reference / np.linalg.norm(reference, axis=1, keepdims=True)

    output.mkdir(parents=True, exist_ok=True)
    target = output / "model.onnx"
    dummy = (
        torch.zeros(1, 8, dtype=torch.long),
        torch.zeros(1, 8, dtype=torch.long),
        torch.zeros(1, 8, dtype=torch.long),
    )
    torch.onnx.export(
        model,
        dummy,
        str(target),
        input_names=["input_ids", "attention_mask", "token_type_ids"],
        output_names=["last_hidden_state"],
        dynamic_axes={
            "input_ids": {0: "batch", 1: "seq"},
            "attention_mask": {0: "batch", 1: "seq"},
            "token_type_ids": {0: "batch", 1: "seq"},
            "last_hidden_state": {0: "batch"},
        },
        opset_version=opset,
        do_constant_folding=True,
    )
    onnx.checker.check_model(str(target))
    # tokenizer 文件随模型一起复制，推理端不依赖 transformers。
    for name in ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json", "vocab.txt", "config.json"):
        (output / name).write_bytes((source / name).read_bytes())

    import onnxruntime as ort

    session = ort.InferenceSession(str(target), providers=["CPUExecutionProvider"])
    feed = {"input_ids": encoded["input_ids"].numpy(), "attention_mask": encoded["attention_mask"].numpy()}
    if "token_type_ids" in encoded and "token_type_ids" in [item.name for item in session.get_inputs()]:
        feed["token_type_ids"] = encoded["token_type_ids"].numpy()
    vectors = session.run(None, feed)[0][:, 0, :]
    vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    similarity = (vectors * reference).sum(axis=1)
    print(f"exported={target} size_mb={target.stat().st_size / 1024 / 1024:.1f}")
    print(f"cosine={similarity.tolist()} min={float(similarity.min()):.4f}")
    if float(similarity.min()) < 0.999:
        raise SystemExit("ONNX 与 PyTorch 输出不一致，导出失败")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="导出 BGE 中文 ONNX")
    parser.add_argument("--source", type=Path, default=Path(".models/bge-small-zh-src"))
    parser.add_argument("--output", type=Path, default=Path(".models/bge-small-zh-v1.5"))
    args = parser.parse_args()
    export(args.source, args.output)
