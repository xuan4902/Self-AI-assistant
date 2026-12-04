"""本地中文 embedding：onnxruntime + tokenizers，不依赖外网和 GPU。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class LocalOnnxEmbedder:
    """加载 BGE 类 BERT 模型，做 CLS 池化和 L2 归一化。"""

    def __init__(self, model_dir: str | Path, max_length: int = 256, threads: int = 2) -> None:
        """加载 tokenizer 和 ONNX 会话；缺文件时抛出明确错误。"""
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.model_dir = Path(model_dir)
        model_path = self.model_dir / "model.onnx"
        tokenizer_path = self.model_dir / "tokenizer.json"
        if not model_path.exists() or not tokenizer_path.exists():
            raise FileNotFoundError(f"embedding model is incomplete: {self.model_dir}")
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.enable_truncation(max_length=max_length)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        self.session = ort.InferenceSession(str(model_path), sess_options=options, providers=["CPUExecutionProvider"])
        self.input_names = {item.name for item in self.session.get_inputs()}
        self._lock = threading.Lock()
        self.dimension = int(self.session.run(None, self._feed(["dimension-probe"]))[0].shape[-1])
        logger.info("本地 embedding 就绪：%s dim=%s", self.model_dir, self.dimension)

    def _feed(self, texts: list[str]) -> dict[str, np.ndarray]:
        """把文本编码成 ONNX 输入张量。"""
        encodings = self.tokenizer.encode_batch(texts)
        feed = {
            "input_ids": np.asarray([item.ids for item in encodings], dtype=np.int64),
            "attention_mask": np.asarray([item.attention_mask for item in encodings], dtype=np.int64),
        }
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros_like(feed["input_ids"])
        return feed

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        """批量编码并归一化；空列表直接返回。"""
        if not texts:
            return []
        with self._lock:
            hidden = self.session.run(None, self._feed(texts))[0]
        vectors = hidden[:, 0, :].astype(np.float32)
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        vectors = vectors / np.clip(norms, 1e-12, None)
        return vectors.tolist()
