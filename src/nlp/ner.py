"""Named Entity Recognition using GLiNER2 ONNX (multilingual, no PyTorch)."""

import logging

from config.settings import settings
from src.nlp.sentences import sentence_spans

logger = logging.getLogger(__name__)

# GLiNER label mapping — map model labels to our standard labels
LABEL_MAP = {
    "person": "PER",
    "persons": "PER",
    "PER": "PER",
    "organization": "ORG",
    "organizations": "ORG",
    "ORG": "ORG",
    "location": "LOC",
    "locations": "LOC",
    "LOC": "LOC",
    "city": "LOC",
    "country": "LOC",
    "misc": "MISC",
    "MISC": "MISC",
    "date": "DATE",
    "event": "EVENT",
}

# Labels to ask GLiNER to detect
# `event` was dropped: it produced only false positives in the eval
# (65 FP / 0 TP, eval/table1.csv). `city` / `country` still map to LOC.
# Override with NEWS_NER_LABELS (comma-separated).
DEFAULT_LABELS = [
    lbl.strip() for lbl in settings.ner_labels.split(",") if lbl.strip()
]

_model = None


def _resolve_model_dir() -> str:
    """Return a local path to the pinned GLiNER2 model snapshot.

    Uses ``huggingface_hub.snapshot_download`` with the pinned ``revision`` so the
    exact model commit is fetched (reproducible, supply-chain safe). Falls back to
    the bare repo id if ``huggingface_hub`` isn't installed (e.g. the Pi target,
    where NER is disabled anyway).
    """
    repo = settings.gliner_model
    revision = settings.gliner_model_revision or None
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        logger.warning("huggingface_hub unavailable; loading %s without a pinned revision", repo)
        return repo
    return snapshot_download(repo_id=repo, revision=revision)


def _verify_model_sha(model_dir: str) -> None:
    """Verify the model against ``gliner_model_sha256`` if it is set.

    Compares the expected sha256 against every ``.onnx`` file in the snapshot and
    passes if any match. Raises ``ValueError`` on mismatch (fail closed).
    """
    import hashlib
    from pathlib import Path

    expected = settings.gliner_model_sha256.strip()
    if not expected:
        return
    onnx_files = list(Path(model_dir).rglob("*.onnx"))
    if not onnx_files:
        logger.warning("No .onnx files in %s; skipping sha verification", model_dir)
        return
    for path in onnx_files:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() == expected:
            logger.info("GLiNER2 model sha256 verified (%s)", path.name)
            return
    raise ValueError(
        f"GLiNER2 model sha256 mismatch: expected {expected} but none of "
        f"{[p.name for p in onnx_files]} matched"
    )


def _patch_tokenizer_loader() -> None:
    """gliner2_onnx loads its tokenizer via transformers.AutoTokenizer.from_pretrained
    without fix_mistral_regex, which emits a warning for the underlying tokenizer and
    can mis-tokenize. Patch it once (idempotent) so the flag is set. Done lazily so
    this module imports without `transformers` (Pi image, CI)."""
    import transformers

    if getattr(transformers.AutoTokenizer, "_news_intel_orig", None) is not None:
        return
    orig = transformers.AutoTokenizer.from_pretrained
    transformers.AutoTokenizer._news_intel_orig = orig

    def _from_pretrained(pretrained_model_name_or_path, *args, **kwargs):
        kwargs.setdefault("fix_mistral_regex", True)
        return orig(pretrained_model_name_or_path, *args, **kwargs)

    transformers.AutoTokenizer.from_pretrained = _from_pretrained


def _load_model():
    """Lazy-load GLiNER2 ONNX model (heavy, only load once)."""
    global _model
    if _model is not None:
        return _model

    try:
        _patch_tokenizer_loader()
        from gliner2_onnx import GLiNER2ONNXRuntime

        # Use the library's Hub helper directly — it handles the filtered
        # snapshot_download (only the required precision's ONNX files) and
        # the pinned revision. _resolve_model_dir is kept for sha verification
        # when gliner_model_sha256 is set, but not for the actual load.
        if settings.gliner_model_sha256.strip():
            sha_dir = _resolve_model_dir()
            _verify_model_sha(sha_dir)

        repo = settings.gliner_model
        revision = settings.gliner_model_revision or None
        logger.info("Loading GLiNER2 ONNX multilingual model %s (revision=%s)", repo, revision)
        _model = GLiNER2ONNXRuntime.from_pretrained(repo, revision=revision)
        logger.info("GLiNER2 ONNX model loaded")
    except Exception as e:
        logger.error("Failed to load GLiNER2 ONNX: %s", e)
        _model = None

    return _model


# GLiNER2 scores every word span against every label, so cost grows with
# words x max_width x labels, and quality drops on very long inputs (the encoder
# was trained on short passages). Feed it sentence-aligned windows instead of
# one huge string; this also removes the old 5000-char cut that silently dropped
# every entity in the back half of long articles.
_CHUNK_CHARS = 1200
_MAX_CHARS = 30_000  # hard cap per article (very long pages are usually boilerplate)
_LABEL_PRIORITY = {"PER": 0, "ORG": 1, "LOC": 2, "EVENT": 3, "MISC": 4, "DATE": 5}


def _chunks(text: str, size: int = _CHUNK_CHARS) -> list[tuple[int, str]]:
    """Split into sentence-aligned windows of ~`size` chars as (offset, chunk)."""
    out: list[tuple[int, str]] = []
    start = end = None
    for s_start, s_end, _ in sentence_spans(text):
        if start is None:
            start, end = s_start, s_end
        elif s_end - start > size:
            out.append((start, text[start:end]))
            start, end = s_start, s_end
        else:
            end = s_end
    if start is not None:
        out.append((start, text[start:end]))
    # A single "sentence" longer than `size` (no punctuation) — hard-split it.
    final: list[tuple[int, str]] = []
    for off, chunk in out:
        for k in range(0, len(chunk), size * 2):
            final.append((off + k, chunk[k : k + size * 2]))
    return [(o, c) for o, c in final if c.strip()]


def _resolve_overlaps(ents: list[dict]) -> list[dict]:
    """Keep one label per overlapping span (GLiNER dedupes only within a label,
    so "Skopje" can come back as both `city` and `location`, or as LOC and ORG).
    Highest confidence wins; ties go to the more specific label."""
    ents = sorted(
        ents, key=lambda e: (-e["confidence"], _LABEL_PRIORITY.get(e["label"], 9))
    )
    kept: list[dict] = []
    for e in ents:
        if all(e["end"] <= k["start"] or e["start"] >= k["end"] for k in kept):
            kept.append(e)
    return sorted(kept, key=lambda e: e["start"])


def model_available() -> bool:
    """True when the GLiNER2 model is (or can be) loaded."""
    return _load_model() is not None


def extract_entities(
    text: str, labels: list[str] | None = None, threshold: float | None = None
) -> list[dict]:
    """
    Extract named entities from text.
    Returns list of dicts: {text, label, start, end, confidence}; offsets index `text`.
    """
    if not text or not text.strip():
        return []

    model = _load_model()
    if model is None:
        return []

    labels = labels or DEFAULT_LABELS
    threshold = settings.ner_threshold if threshold is None else threshold

    results: list[dict] = []
    for offset, chunk in _chunks(text[:_MAX_CHARS]):
        try:
            predictions = model.extract_entities(chunk, labels, threshold=threshold)
        except Exception as e:
            logger.warning("GLiNER2 extraction failed on a chunk: %s", e)
            continue
        for ent in predictions:
            results.append({
                "text": ent.text,
                "label": LABEL_MAP.get(ent.label.lower(), ent.label.upper()),
                "start": ent.start + offset,
                "end": ent.end + offset,
                "confidence": round(ent.score, 4),
            })
    return _resolve_overlaps(results)

