"""Multilingual transformer sentiment via ONNX (Phase 8).

Loads a 3-class (negative / neutral / positive) ONNX sentiment classifier and its
`tokenizers` JSON from local paths. The model is swappable without code changes:

  NEWS_SENTIMENT_MODEL_PATH       ONNX file      (default /app/models/sentiment.onnx)
  NEWS_SENTIMENT_TOKENIZER_PATH   tokenizer.json (default: sentiment_tokenizer.json
                                                  next to the model)
  NEWS_SENTIMENT_CONFIG_PATH      HF config.json (default: sentiment_config.json next
                                                  to the model, if present) — its
                                                  `id2label` gives the class order
  NEWS_SENTIMENT_MAX_TOKENS       truncation length (default 512)
  NEWS_SENTIMENT_BATCH_SIZE       texts per inference call (default 4)

The VPS image bakes Horizon-Labs/multilingual-sentiment-base (mmBERT-base, int8;
chosen on eval/run_sentiment.py: macro-F1 0.65 vs 0.26 for the previous
tweet-trained XLM-R on SADEmma mk/sq news). Without a config the class order is
assumed to be negative, neutral, positive.
Returns None when the model is unavailable so callers fall back to the lexicon
(mk/sq/tr) / VADER (en) paths. eval/run_sentiment.py uses the same class to
compare candidate models, so evaluation and production share one code path.
"""

import json
import logging
import os
import threading

from config.settings import settings

logger = logging.getLogger(__name__)

_LABEL_MAP = {"neg": "neg", "neutral": "neutral", "pos": "pos"}
_DEFAULT_ORDER = ("neg", "neutral", "pos")
_PAD_TOKENS = ("<pad>", "[PAD]", "<|pad|>", "<|padding|>")


def resolve_label_indices(id2label: dict | None, n_classes: int) -> dict[str, int]:
    """Map our canonical labels (neg / neutral / pos) to output indices.

    Uses the model's `id2label` names ("negative", "NEG", "Neutral", ...);
    without them, assumes the default negative / neutral / positive order.
    """
    if id2label:
        out: dict[str, int] = {}
        for idx, name in id2label.items():
            n = str(name).lower()
            key = (
                "neg" if "neg" in n else "pos" if "pos" in n else "neutral" if "neu" in n else None
            )
            if key and key not in out:
                out[key] = int(idx)
        if {"neg", "pos"} <= out.keys():
            return out
        logger.warning("Unrecognised sentiment labels %s; assuming default order", id2label)
    if n_classes != 3:
        raise ValueError(f"cannot infer label order for a {n_classes}-class model")
    return {k: i for i, k in enumerate(_DEFAULT_ORDER)}


def _pad_id(tokenizer) -> int:
    pad = getattr(tokenizer, "padding", None)
    if pad and pad.get("pad_id") is not None:
        return int(pad["pad_id"])
    for tok in _PAD_TOKENS:
        tid = tokenizer.token_to_id(tok)
        if tid is not None:
            return int(tid)
    return 0


class OnnxSentimentModel:
    """A loaded ONNX sentiment classifier. Thread-safe for inference."""

    def __init__(
        self,
        model_path: str,
        tokenizer_path: str,
        config_path: str | None = None,
        max_tokens: int = 512,
        threads: int | None = None,
    ) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        so = ort.SessionOptions()
        # Cap threads so ORT does not oversubscribe the Pi's few cores.
        so.intra_op_num_threads = threads or min(os.cpu_count() or 1, 4)
        so.inter_op_num_threads = 1
        # Batches vary in length; the arena keeps the largest allocation forever
        # (measured: 1.42 -> 1.24 GB peak for mmBERT-base at 512 tokens x 4).
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        self.session = ort.InferenceSession(
            model_path, sess_options=so, providers=["CPUExecutionProvider"]
        )
        self.tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer.enable_truncation(max_length=max_tokens)
        self.tokenizer.no_padding()  # we pad per batch ourselves
        self.pad_id = _pad_id(self.tokenizer)

        id2label = None
        if config_path and os.path.exists(config_path):
            with open(config_path, encoding="utf-8") as f:
                id2label = json.load(f).get("id2label")
        n_out = self.session.get_outputs()[0].shape[-1]
        n_classes = n_out if isinstance(n_out, int) else len(id2label or _DEFAULT_ORDER)
        self.labels = resolve_label_indices(id2label, n_classes)
        self.name = os.path.basename(os.path.dirname(model_path)) or model_path

    def _feeds(self, encodings) -> dict:
        import numpy as np

        width = max(len(e.ids) for e in encodings)
        ids = np.full((len(encodings), width), self.pad_id, dtype=np.int64)
        mask = np.zeros((len(encodings), width), dtype=np.int64)
        for row, enc in enumerate(encodings):
            ids[row, : len(enc.ids)] = enc.ids
            mask[row, : len(enc.ids)] = 1
        feeds = {}
        for inp in self.session.get_inputs():
            name = inp.name.lower()
            if "attention" in name:
                feeds[inp.name] = mask
            elif "token_type" in name:
                feeds[inp.name] = np.zeros_like(ids)
            else:
                feeds[inp.name] = ids
        return feeds

    def _to_result(self, logits) -> dict:
        import numpy as np

        z = np.asarray(logits, dtype=np.float64)
        probs = np.exp(z - z.max())
        probs /= probs.sum()
        scores = {k: float(probs[i]) for k, i in self.labels.items()}
        label = max(scores, key=lambda k: scores[k])
        # Signed polarity P(pos) - P(neg): continuous across labels, so story /
        # source / trend averages are meaningful.
        signed = scores.get("pos", 0.0) - scores.get("neg", 0.0)
        return {
            "score": round(signed, 4),
            "label": _LABEL_MAP[label],
            "method": "transformer",
            "confidence": round(scores[label], 4),
        }

    def predict(self, texts: list[str], max_batch: int = 4) -> list[dict]:
        """Score texts with padded batched inference; empty texts are neutral.

        Texts are batched by token length so short articles are not padded to
        the longest one; results come back in input order.
        """
        out: list[dict] = [
            {"score": 0.0, "label": "neutral", "method": "none", "confidence": 0.0}
            for _ in texts
        ]
        idx = [i for i, t in enumerate(texts) if t and t.strip()]
        if not idx:
            return out
        encs = self.tokenizer.encode_batch([texts[i] for i in idx], add_special_tokens=True)
        order = sorted(range(len(idx)), key=lambda k: len(encs[k].ids))
        for start in range(0, len(order), max(1, max_batch)):
            ks = order[start : start + max_batch]
            logits = self.session.run(None, self._feeds([encs[k] for k in ks]))[0]
            for k, row in zip(ks, logits):
                out[idx[k]] = self._to_result(row)
        return out


def configured_paths() -> tuple[str, str, str]:
    """(model, tokenizer, config) paths from settings, with sibling-file defaults."""
    model = settings.sentiment_model_path
    base = os.path.dirname(model)
    tok = settings.sentiment_tokenizer_path or os.path.join(base, "sentiment_tokenizer.json")
    cfg = settings.sentiment_config_path or os.path.join(base, "sentiment_config.json")
    return model, tok, cfg


_model: OnnxSentimentModel | None = None
_loaded = False
_lock = threading.Lock()


def get_model() -> OnnxSentimentModel | None:
    """The process-wide configured model, or None if it is not installed."""
    global _model, _loaded
    if _loaded:
        return _model
    with _lock:
        if _loaded:
            return _model
        model_path, tok_path, cfg_path = configured_paths()
        if not (os.path.exists(model_path) and os.path.exists(tok_path)):
            logger.info(
                "Sentiment ONNX model not found at %s — transformer disabled (using fallback).",
                model_path,
            )
        else:
            try:
                _model = OnnxSentimentModel(
                    model_path, tok_path, cfg_path, max_tokens=settings.sentiment_max_tokens
                )
                logger.info("Sentiment model loaded: %s (labels %s)", model_path, _model.labels)
            except Exception as e:  # pragma: no cover - environment dependent
                logger.warning("Failed to load sentiment ONNX model: %s", e)
        _loaded = True
    return _model


def transformer_sentiment_batch(
    texts: list[str], max_batch: int | None = None
) -> list[dict] | None:
    """Score many texts with the configured model. None if it is unavailable."""
    model = get_model()
    if model is None:
        return None
    try:
        return model.predict(texts, max_batch=max_batch or settings.sentiment_batch_size)
    except Exception as e:  # pragma: no cover - model/format dependent
        logger.warning("Transformer sentiment inference failed: %s", e)
        return None


def transformer_sentiment(text: str) -> dict | None:
    """Return {score, label, method, confidence} or None if unavailable."""
    if not text or not text.strip():
        return None
    res = transformer_sentiment_batch([text])
    return res[0] if res else None
