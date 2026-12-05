#!/usr/bin/env python
"""Compare sentiment models on labelled news articles, per language.

Data: eval/data/sentiment/sademma.jsonl (mk, sq; eval/fetch_sademma.py) plus any
annotated eval/data/sentiment/manual_*.jsonl (tr, en; eval/sample_sentiment.py).
Every model sees exactly the text production scores (`_sentiment_text`: title +
body) and ONNX models run through the production class
(src.nlp.sentiment_onnx.OnnxSentimentModel), so a result here is what you get
after switching NEWS_SENTIMENT_MODEL_PATH.

    python eval/run_sentiment.py                              # default candidates
    python eval/run_sentiment.py --model current --model horizon-base
    python eval/run_sentiment.py --model mine=/path/to/model_dir
    python eval/run_sentiment.py --model qwen=llm:http://localhost:11434/v1#qwen3:8b

Model specs (`--model NAME` or `--model NAME=SPEC`):
  current            the configured production model (falls back to the baked
                     cardiffnlp ONNX from Hugging Face when not installed locally)
  lexicon            lexicon (mk/sq/tr) / VADER (en) fallback baseline
  hf:REPO[@REV]:FILE ONNX file in a Hugging Face repo (+ its tokenizer.json,
                     config.json); the resolved commit is recorded
  DIR                local dir with one *.onnx, tokenizer.json, config.json
  llm:URL#MODEL      OpenAI-compatible chat endpoint (Ollama, llama.cpp, vLLM),
                     zero-shot with the annotation guideline's definition

Writes eval/sentiment_predictions.jsonl (ids + labels only, no article text)
and eval/table_sentiment.{csv,md,tex}: macro-F1 per language with a seeded
bootstrap 95% CI, accuracy, per-class F1 and ms/article.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import random
import re
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.utils import provenance_header, write_jsonl_with_header  # noqa: E402

DATA_DIR = ROOT / "eval" / "data" / "sentiment"
CLASSES = ("neg", "neutral", "pos")
PRESETS = {
    "current": "current",
    "lexicon": "lexicon",
    "horizon-base": "hf:Horizon-Labs/multilingual-sentiment-base:onnx/model_quantized.onnx",
    "horizon-small": "hf:Horizon-Labs/multilingual-sentiment-small:onnx/model_quantized.onnx",
}
DEFAULT_MODELS = ["current", "lexicon", "horizon-base", "horizon-small"]
BAKED_CURRENT = "hf:onnx-community/twitter-xlm-roberta-base-sentiment-ONNX:onnx/model_int8.onnx"

LLM_PROMPT = (
    "You label the overall sentiment of news articles, as perceived by a typical "
    "reader of the article as a whole: is it good news, bad news, or neither? "
    "Reporting on negative events (crime, conflict, disasters, scandals) is "
    "negative; positive developments are positive; factual or balanced reporting "
    "is neutral. Answer with exactly one word: negative, neutral or positive."
)


# ---- data ---------------------------------------------------------------------


def load_dataset(paths: list[Path]) -> list[dict]:
    rows, seen = [], set()
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if "_provenance" in obj or obj.get("label") not in CLASSES or obj["id"] in seen:
                continue
            seen.add(obj["id"])
            rows.append(obj)
    return rows


def production_text(row: dict) -> str:
    from src.nlp.analyze import _sentiment_text

    return _sentiment_text(
        SimpleNamespace(title=row.get("title") or "", content=row.get("text") or "", summary=None)
    )


# ---- metrics ------------------------------------------------------------------


def scores(gold: list[str], pred: list[str]) -> dict:
    """Accuracy, macro-F1 and per-class P/R/F1 over CLASSES."""
    out: dict = {"n": len(gold)}
    f1s = []
    for c in CLASSES:
        tp = sum(g == c and p == c for g, p in zip(gold, pred))
        fp = sum(g != c and p == c for g, p in zip(gold, pred))
        fn = sum(g == c and p != c for g, p in zip(gold, pred))
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        out[f"f1_{c}"] = f1
        f1s.append(f1)
    out["macro_f1"] = sum(f1s) / len(f1s)
    out["accuracy"] = sum(g == p for g, p in zip(gold, pred)) / len(gold) if gold else 0.0
    return out


def bootstrap_ci(gold: list[str], pred: list[str], n: int = 1000, seed: int = 42) -> tuple:
    """Percentile 95% CI of macro-F1 over article resamples."""
    if not gold:
        return (0.0, 0.0)
    rng = random.Random(seed)
    idx = range(len(gold))
    vals = sorted(
        scores([gold[i] for i in s], [pred[i] for i in s])["macro_f1"]
        for s in ([rng.choice(idx) for _ in idx] for _ in range(n))
    )
    return (vals[int(0.025 * n)], vals[int(0.975 * n) - 1])


def confusion(gold: list[str], pred: list[str]) -> dict:
    return {g: {p: sum(a == g and b == p for a, b in zip(gold, pred)) for p in CLASSES}
            for g in CLASSES}


# ---- backends -----------------------------------------------------------------


def _hf_files(spec: str) -> tuple[str, str, str | None, str]:
    """hf:REPO[@REV]:FILE -> (onnx, tokenizer, config|None, resolved commit)."""
    from huggingface_hub import hf_hub_download

    repo, _, file = spec[3:].partition(":")
    repo, _, rev = repo.partition("@")
    get = lambda f: hf_hub_download(repo, f, revision=rev or None)  # noqa: E731
    onnx = get(file)
    tok = get("tokenizer.json")
    try:
        cfg = get("config.json")
    except Exception:
        cfg = None
    m = re.search(r"snapshots/([0-9a-f]{40})/", onnx)
    return onnx, tok, cfg, f"{repo}@{m.group(1) if m else rev or 'main'}"


class OnnxBackend:
    def __init__(self, onnx: str, tok: str, cfg: str | None, ref: str, max_tokens: int):
        from src.nlp.sentiment_onnx import OnnxSentimentModel

        self.model = OnnxSentimentModel(onnx, tok, cfg, max_tokens=max_tokens)
        self.ref = ref

    def predict(self, rows: list[dict]) -> list[tuple[str, float]]:
        res = self.model.predict([production_text(r) for r in rows])
        return [(r["label"], r["score"]) for r in res]


class LexiconBackend:
    ref = "lexicon/vader"

    def predict(self, rows: list[dict]) -> list[tuple[str, float]]:
        from src.nlp.sentiment import _fallback

        out = []
        for r in rows:
            res = _fallback(production_text(r), r["lang"])
            out.append((res["label"], float(res["score"])))
        return out


class LlmBackend:
    def __init__(self, spec: str, max_chars: int = 4000):
        self.url, _, self.model = spec[4:].partition("#")
        self.url = self.url.rstrip("/") + "/chat/completions"
        self.max_chars = max_chars
        self.ref = f"llm:{self.model}"

    def _one(self, text: str) -> str:
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": LLM_PROMPT},
                {"role": "user", "content": text[: self.max_chars]},
            ],
        }).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as r:
            answer = json.load(r)["choices"][0]["message"]["content"].lower()
        answer = re.sub(r"<think>.*?</think>", "", answer, flags=re.S)
        m = re.search(r"\b(negative|neutral|positive)\b", answer)
        return {"negative": "neg", "positive": "pos"}.get(m.group(1), "neutral") if m else "neutral"

    def predict(self, rows: list[dict]) -> list[tuple[str, float]]:
        labels = [self._one(production_text(r)) for r in rows]
        return [(lab, {"neg": -1.0, "neutral": 0.0, "pos": 1.0}[lab]) for lab in labels]


def make_backend(spec: str, max_tokens: int):
    if spec == "lexicon":
        return LexiconBackend()
    if spec.startswith("llm:"):
        return LlmBackend(spec)
    if spec == "current":
        from src.nlp.sentiment_onnx import configured_paths

        onnx, tok, cfg = configured_paths()
        if Path(onnx).exists() and Path(tok).exists():
            return OnnxBackend(onnx, tok, cfg if Path(cfg).exists() else None,
                               f"local:{onnx}", max_tokens)
        spec = BAKED_CURRENT
    if spec.startswith("hf:"):
        return OnnxBackend(*_hf_files(spec), max_tokens=max_tokens)
    d = Path(spec)
    onnx = next(iter(sorted(d.glob("*.onnx"))), None)
    if onnx is None:
        raise SystemExit(f"no .onnx file in {d}")
    cfg = d / "config.json"
    return OnnxBackend(str(onnx), str(d / "tokenizer.json"),
                       str(cfg) if cfg.exists() else None, f"local:{d}", max_tokens)


# ---- tables -------------------------------------------------------------------


def write_tables(results: list[dict], stem: Path) -> None:
    cols = ["model", "lang", "n", "macro_f1", "ci_low", "ci_high", "accuracy",
            "f1_neg", "f1_neutral", "f1_pos", "ms_per_article"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in results:
        w.writerow({k: (f"{v:.4f}" if isinstance(v, float) else v) for k, v in r.items()})
    stem.with_suffix(".csv").write_text(buf.getvalue(), encoding="utf-8")

    langs = sorted({r["lang"] for r in results} - {"all"}) + ["all"]
    models = list(dict.fromkeys(r["model"] for r in results))
    cell = {(r["model"], r["lang"]): r for r in results}

    def fmt(r: dict | None) -> str:
        if not r:
            return "–"
        return f"{r['macro_f1']:.3f} [{r['ci_low']:.2f}–{r['ci_high']:.2f}]"

    md = ["| model | " + " | ".join(f"{lg} (n={cell.get((models[0], lg), {}).get('n', 0)})"
                                     for lg in langs) + " | ms/article |",
          "|---|" + "---|" * (len(langs) + 1)]
    for m in models:
        ms = cell.get((m, "all"), {}).get("ms_per_article", 0.0)
        md.append(f"| {m} | " + " | ".join(fmt(cell.get((m, lg))) for lg in langs)
                  + f" | {ms:.1f} |")
    md.append("")
    md.append("Macro-F1 over negative / neutral / positive, bootstrap 95% CI in brackets.")
    stem.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")

    tex = ["\\begin{tabular}{l" + "c" * len(langs) + "}", "\\toprule",
           "Model & " + " & ".join(langs) + " \\\\", "\\midrule"]
    for m in models:
        best = {lg: max((cell.get((x, lg), {}).get("macro_f1", 0) for x in models)) for lg in langs}
        vals = []
        for lg in langs:
            r = cell.get((m, lg))
            v = f"{r['macro_f1']:.3f}" if r else "--"
            vals.append(f"\\textbf{{{v}}}" if r and r["macro_f1"] == best[lg] else v)
        tex.append(m.replace("_", "\\_") + " & " + " & ".join(vals) + " \\\\")
    tex += ["\\bottomrule", "\\end{tabular}"]
    stem.with_suffix(".tex").write_text("\n".join(tex) + "\n", encoding="utf-8")


# ---- main ---------------------------------------------------------------------


def parse_models(specs: list[str]) -> list[tuple[str, str]]:
    out = []
    for s in specs:
        name, eq, spec = s.partition("=")
        out.append((name, spec if eq else PRESETS.get(name, name)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", nargs="*",
                    help="labelled JSONL files (default: eval/data/sentiment/*)")
    ap.add_argument("--model", action="append", help="NAME or NAME=SPEC (repeatable)")
    ap.add_argument("--max-tokens", type=int, default=512)
    ap.add_argument("--bootstrap", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="eval/sentiment_predictions.jsonl")
    ap.add_argument("--table", default="eval/table_sentiment")
    args = ap.parse_args()

    paths = [Path(p) for p in args.data] if args.data else sorted(
        p for p in DATA_DIR.glob("*.jsonl") if not p.name.endswith(".failed.jsonl")
    )
    rows = load_dataset(paths)
    if not rows:
        raise SystemExit("No labelled rows. Run eval/fetch_sademma.py and/or annotate "
                         "eval/sample_sentiment.py output first.")
    langs = sorted({r["lang"] for r in rows})
    print(f"{len(rows)} labelled articles: "
          + ", ".join(f"{lg}={sum(r['lang'] == lg for r in rows)}" for lg in langs),
          file=sys.stderr)

    results, preds_out, refs = [], [], {}
    for name, spec in parse_models(args.model or DEFAULT_MODELS):
        print(f"[{name}] loading {spec}", file=sys.stderr)
        backend = make_backend(spec, args.max_tokens)
        refs[name] = backend.ref
        t0 = time.perf_counter()
        preds = backend.predict(rows)
        ms = (time.perf_counter() - t0) * 1000 / len(rows)
        for r, (lab, sc) in zip(rows, preds):
            preds_out.append({"id": r["id"], "lang": r["lang"], "gold": r["label"],
                              "model": name, "pred": lab, "score": round(sc, 4)})
        for lg in langs + ["all"]:
            sel = [i for i, r in enumerate(rows) if lg == "all" or r["lang"] == lg]
            gold = [rows[i]["label"] for i in sel]
            pred = [preds[i][0] for i in sel]
            lo, hi = bootstrap_ci(gold, pred, args.bootstrap, args.seed)
            results.append({"model": name, "lang": lg, **scores(gold, pred), "ci_low": lo,
                            "ci_high": hi, "ms_per_article": ms,
                            "confusion": confusion(gold, pred)})
        overall = results[-1]
        print(f"[{name}] macro-F1 all={overall['macro_f1']:.3f} "
              f"[{overall['ci_low']:.3f}–{overall['ci_high']:.3f}] ({ms:.1f} ms/article)",
              file=sys.stderr)

    header = provenance_header(args.seed)
    header.update({"models": refs, "data": [str(p) for p in paths], "max_tokens": args.max_tokens})
    write_jsonl_with_header(Path(args.out), header, preds_out)
    stem = Path(args.table)
    write_tables(results, stem)
    stem.with_suffix(".json").write_text(
        json.dumps({"_provenance": header, "results": results}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(stem.with_suffix(".md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
