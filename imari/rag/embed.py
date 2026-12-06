"""
Embeddings: turning text into vectors whose distance reflects similarity of meaning.

  fastembed  BAAI/bge-small-en-v1.5 (384 dimensions, ~70 MB ONNX model, runs on CPU, no PyTorch).
             Downloaded once from Hugging Face into a local cache. Understands paraphrases:
             "how long can a bank wait before reporting?" lands near "due 15 days after month end".
  hashing    no model: words and word pairs hashed into 384 dimensions. Fully offline and
             deterministic (CI, tests), but it only matches shared words, not meaning.

Both give unit-length 384-dimensional vectors, so the database schema doesn't change. Each chunk
records which embedder produced it; vectors from different models are never compared.
"""
from __future__ import annotations

import hashlib
import os
import re

import numpy as np

from imari import config

DIM = 384
_WORD = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
_STOP = set("""a an and are as at be by can do does for from has have how i if in is it its may must of on or
shall should that the their there these this to was were what when which who will with within would""".split())


def _normalise(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


class HashingEmbedder:
    name = "hashing-v1"

    @staticmethod
    def _stem(w: str) -> str:
        for suffix in ("ing", "ed", "es", "s"):
            if len(w) > 4 and w.endswith(suffix):
                return w[: -len(suffix)]
        return w

    def _vector(self, text: str) -> np.ndarray:
        words = [self._stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP]
        features = words + [f"{a}_{b}" for a, b in zip(words, words[1:], strict=False)]
        v = np.zeros(DIM, dtype=np.float32)
        for f in features:
            h = hashlib.blake2b(f.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % DIM
            v[idx] += 1.0 if h[4] & 1 else -1.0
        return np.sign(v) * np.log1p(np.abs(v))           # damp repeated words

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return _normalise(np.array([self._vector(t) for t in texts], dtype=np.float32))

    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_passages([text])[0]


class FastEmbedder:
    def __init__(self, model: str | None = None):
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise RuntimeError("fastembed is not installed: pip install fastembed (or set EMBEDDER=hashing)") from exc
        self.model_name = model or config.EMBEDDING_MODEL
        self.name = f"fastembed:{self.model_name}"
        self._model = TextEmbedding(self.model_name, cache_dir=config.FASTEMBED_CACHE)
        if self._model.embedding_size != DIM:
            raise RuntimeError(f"{self.model_name} gives {self._model.embedding_size} dimensions; the schema "
                               f"stores {DIM}. Pick a {DIM}-dimension model or change rag.chunk.embedding.")

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return _normalise(np.array(list(self._model.passage_embed(texts)), dtype=np.float32))

    def embed_query(self, text: str) -> np.ndarray:
        return _normalise(np.array(list(self._model.query_embed(text)), dtype=np.float32))[0]


_cache: dict[str, object] = {}


def get(kind: str | None = None):
    kind = kind or config.EMBEDDER
    if kind not in _cache:
        if kind == "hashing":
            _cache[kind] = HashingEmbedder()
        elif kind == "fastembed":
            _cache[kind] = FastEmbedder()
        else:
            raise ValueError(f"unknown EMBEDDER {kind!r}: use fastembed or hashing")
    return _cache[kind]


def to_pgvector(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
