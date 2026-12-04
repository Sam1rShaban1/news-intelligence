"""Text embeddings for semantic (nearest-neighbour) search.

VPS tier: fastembed (ONNX, no PyTorch) running
`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`, a 384-dim model
covering mk / sq / tr / en (50+ languages); weights download on first use into
the HF cache. Without fastembed (Pi build, tests) a deterministic hashing encoder
produces 384-dim unit vectors so the pipeline still works end to end, with a
much weaker signal.

The embedder is a process-wide singleton: loading the model per request / per
worker cycle was the dominant cost of semantic search.
"""

import hashlib
import logging
import math
import re
import threading

logger = logging.getLogger(__name__)

EMBED_DIM = 384
FASTEMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
# The model's context is 128 word-pieces; more text only costs tokenization time.
MAX_EMBED_CHARS = 1500


class _HashingEmbedder:
    """Deterministic, dependency-free multilingual-ish encoder (baseline)."""

    dim = EMBED_DIM
    name = "hashing"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def _embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = re.findall(r"\w+", (text or "").lower())
        if not tokens:
            tokens = [text[i : i + 3] for i in range(len(text or "") - 2)]
        for tok in tokens:
            h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
            idx = h % self.dim
            vec[idx] += 1.0 if (h >> 9) & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0.0:
            return vec
        return [v / norm for v in vec]


class _FastEmbed:
    dim = EMBED_DIM
    name = FASTEMBED_MODEL

    def __init__(self, model) -> None:
        self.model = model

    def embed(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        out = []
        for v in self.model.embed([t[:MAX_EMBED_CHARS] for t in texts], batch_size=32):
            v = np.asarray(v, dtype=np.float32)
            n = float(np.linalg.norm(v)) or 1.0
            out.append([float(x) for x in v / n])
        return out


_embedder = None
_lock = threading.Lock()


def get_embedder():
    """Return the shared embedder (real model preferred, hashing fallback)."""
    global _embedder
    if _embedder is not None:
        return _embedder
    with _lock:
        if _embedder is not None:
            return _embedder
        try:
            from fastembed import TextEmbedding

            _embedder = _FastEmbed(TextEmbedding(model_name=FASTEMBED_MODEL))
            logger.info("Using fastembed %s for article embeddings", FASTEMBED_MODEL)
        except Exception as e:  # pragma: no cover - depends on installed extras
            logger.info("fastembed unavailable (%s); using hashing embedder", e)
            _embedder = _HashingEmbedder()
    return _embedder


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
