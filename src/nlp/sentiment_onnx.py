"""Multilingual transformer sentiment via ONNX (Phase 8).

Loads a small ONNX sentiment classifier + tokenizer from a local path
(default /app/models/sentiment.onnx + sentiment_tokenizer.json). Returns None
when the model is unavailable so callers transparently fall back to the
lexicon (mk/sq/tr) / VADER (en) paths. Keeps the heavy ML off the fetch/extract
worker and CPU-friendly via onnxruntime.
"""

import logging
import os

from config.settings import settings

logger = logging.getLogger(__name__)

# cardiffnlp/twitter-xlm-roberta-base-sentiment-latest label order.
_RAW_LABELS = ["negative", "neutral", "positive"]
_LABEL_MAP = {"negative": "neg", "neutral": "neutral", "positive": "pos"}
# XLM-RoBERTa <pad> token id (attention-masked out, so its value only needs to be valid).
_PAD_ID = 1

_session = None
_tokenizer = None
_loaded = False


def _load() -> tuple:
    global _session, _tokenizer, _loaded
    if _loaded:
        return _session, _tokenizer

    model_path = settings.sentiment_model_path
    tok_path = os.path.join(os.path.dirname(model_path), "sentiment_tokenizer.json")
    _loaded = True

    if not (os.path.exists(model_path) and os.path.exists(tok_path)):
        logger.info(
            "Sentiment ONNX model not found at %s — transformer disabled (using fallback).",
            model_path,
        )
        _session, _tokenizer = None, None
        return _session, _tokenizer

    try:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        # Cap intra-op threads so ORT doesn't oversubscribe the Pi's few cores
        # (avoids contention with the fetch/extract workers running alongside).
        so = ort.SessionOptions()
        so.intra_op_num_threads = min(os.cpu_count() or 1, 4)
        so.inter_op_num_threads = 1
        _session = ort.InferenceSession(
            model_path, sess_options=so, providers=["CPUExecutionProvider"]
        )
        _tokenizer = Tokenizer.from_file(tok_path)
        # Truncation is configured on the tokenizer object, not per encode() call
        # (the `tokenizers` API rejects max_length/truncation kwargs on encode).
        try:
            _tokenizer.enable_truncation(max_length=512)
        except Exception:  # already configured / unsupported — non-fatal
            pass
    except Exception as e:  # pragma: no cover - environment dependent
        logger.warning("Failed to load sentiment ONNX model: %s", e)
        _session, _tokenizer = None, None
    return _session, _tokenizer


def _feeds(session, encodings) -> dict:
    """Build padded int64 feeds for a batch of `tokenizers` encodings."""
    import numpy as np

    width = max(len(e.ids) for e in encodings)
    ids = np.full((len(encodings), width), _PAD_ID, dtype=np.int64)
    mask = np.zeros((len(encodings), width), dtype=np.int64)
    for row, enc in enumerate(encodings):
        ids[row, : len(enc.ids)] = enc.ids
        mask[row, : len(enc.ids)] = 1
    feeds = {}
    for inp in session.get_inputs():
        name = inp.name.lower()
        if "attention" in name:
            feeds[inp.name] = mask
        elif "token_type" in name:
            feeds[inp.name] = np.zeros_like(ids)
        else:
            feeds[inp.name] = ids
    return feeds


def _to_result(logits) -> dict:
    import numpy as np

    z = np.asarray(logits, dtype=np.float64)
    probs = np.exp(z - z.max())
    probs /= probs.sum()
    idx = int(probs.argmax())
    raw = _RAW_LABELS[idx] if idx < len(_RAW_LABELS) else "neutral"
    label = _LABEL_MAP.get(raw, "neutral")
    conf = float(probs[idx])
    # Signed polarity: P(pos) - P(neg). Unlike "confidence of the argmax label",
    # this is continuous across labels, so averages (story / source / trend
    # aggregates) are meaningful.
    signed = float(probs[2] - probs[0]) if len(probs) == 3 else 0.0
    return {
        "score": round(signed, 4),
        "label": label,
        "method": "transformer",
        "confidence": round(conf, 4),
    }


def transformer_sentiment_batch(texts: list[str], max_batch: int = 16) -> list[dict] | None:
    """Score many texts with padded batched inference. None if model unavailable.

    Empty texts get a neutral result without touching the model.
    """
    session, tokenizer = _load()
    if session is None or tokenizer is None:
        return None
    out: list[dict | None] = [None] * len(texts)
    todo = [(i, t) for i, t in enumerate(texts) if t and t.strip()]
    for i, t in enumerate(texts):
        if not (t and t.strip()):
            out[i] = {"score": 0.0, "label": "neutral", "method": "none", "confidence": 0.0}
    try:
        for start in range(0, len(todo), max_batch):
            chunk = todo[start : start + max_batch]
            encs = tokenizer.encode_batch([t for _, t in chunk], add_special_tokens=True)
            logits = session.run(None, _feeds(session, encs))[0]
            for (i, _), row in zip(chunk, logits):
                out[i] = _to_result(row)
    except Exception as e:  # pragma: no cover - model/format dependent
        logger.warning("Transformer sentiment inference failed: %s", e)
        return None
    return out  # type: ignore[return-value]


def transformer_sentiment(text: str) -> dict | None:
    """Return {score, label, method, confidence} or None if unavailable."""
    if not text or not text.strip():
        return None
    res = transformer_sentiment_batch([text])
    return res[0] if res else None
