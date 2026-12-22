"""文本向量。只有这个模块认识具体的模型，以后换模型改这里、改表的维数、把向量全部重算。

在本机和 Actions 上用 fastembed（ONNX）计算，不花 LLM 额度。模型文件从 Hugging Face 下载，
pip 的 --require-hashes 管不到它，所以加载前核对 sha256：内容变了，新旧向量就不能混用。
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np

from workflow import config

CACHE_DIR = config.BASE_DIR / ".cache" / "fastembed"
_SHA256 = {
    "model_optimized.onnx": "51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}


class ModelFilesChanged(RuntimeError):
    """下载到的模型文件和固定的版本不一样。"""


def verify(folder: Path) -> None:
    for name, expected in _SHA256.items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
            raise ModelFilesChanged(name)


@lru_cache(maxsize=1)
def _model():
    from fastembed import TextEmbedding      # 导入要一两秒，用到时才导入

    try:                                     # 有缓存就不联网
        model = TextEmbedding(config.EMBED_MODEL, cache_dir=str(CACHE_DIR), local_files_only=True)
    except Exception:  # noqa: BLE001  各版本抛的类型不同；没有缓存就去下载
        model = TextEmbedding(config.EMBED_MODEL, cache_dir=str(CACHE_DIR))
    verify(Path(model.model._model_dir))
    return model


def embed(texts: list[str]) -> np.ndarray:
    """每段一行、长度为 1 的向量，点积就是余弦相似度。超过 512 token 的部分会被模型截掉，调用方负责切短。"""
    if not texts:
        return np.empty((0, config.EMBED_DIM), dtype=np.float32)
    vectors = np.array(list(_model().embed(texts, batch_size=32)), dtype=np.float32)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def to_pg(vector: np.ndarray) -> str:
    """pgvector 的文本写法，不需要额外的 Python 包。"""
    return "[" + ",".join(f"{x:.7g}" for x in vector.tolist()) + "]"
