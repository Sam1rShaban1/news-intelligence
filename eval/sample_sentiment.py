#!/usr/bin/env python
"""Sample articles from the live DB for manual sentiment annotation (tr / en).

SADEmma covers mk and sq; Turkish and English need an in-house set. This writes
one JSONL per language with `label: null`; annotators fill `label` with
neg / neutral / pos following eval/sentiment_guideline.md. Rows left null are
ignored by eval/run_sentiment.py.

    docker compose run --rm worker eval/sample_sentiment.py --langs tr,en --per-lang 100

Seeded and stratified: no single source contributes more than `--max-share` of a
language's sample. Article text is copyrighted: output stays local (gitignored).
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.utils import ensure_seed, provenance_header  # noqa: E402

OUT_DIR = ROOT / "eval" / "data" / "sentiment"


def capped_sample(recs: list[tuple], n: int, max_share: float, rng: random.Random) -> list[tuple]:
    """Pick up to `n` (article, source) pairs, at most max_share*n per source."""
    cap = max(1, int(n * max_share))
    recs = recs[:]
    rng.shuffle(recs)
    counts: collections.Counter = collections.Counter()
    picked = []
    for art, src in recs:
        if counts[src] < cap:
            picked.append((art, src))
            counts[src] += 1
            if len(picked) == n:
                break
    return picked


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--langs", default="tr,en")
    ap.add_argument("--per-lang", type=int, default=100)
    ap.add_argument("--max-share", type=float, default=0.25)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    args = ap.parse_args()

    from sqlalchemy import select

    from src.db.models.article import Article
    from src.db.models.source import Source
    from src.db.session import SessionLocal

    ensure_seed(args.seed)
    rng = random.Random(args.seed)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with SessionLocal() as session:
        for lang in [x.strip() for x in args.langs.split(",") if x.strip()]:
            recs = session.execute(
                select(Article, Source.name)
                .join(Source, Source.id == Article.source_id)
                .where(
                    Article.language == lang,
                    Article.status.in_(["sentiment_done", "analyzed"]),
                    Article.content.isnot(None),
                )
                .order_by(Article.id)
            ).all()
            picked = capped_sample([(a, s or "unknown") for a, s in recs], args.per_lang,
                                   args.max_share, rng)
            path = out_dir / f"manual_{lang}.jsonl"
            if path.exists():
                print(f"{path} exists; not overwriting annotations", file=sys.stderr)
                continue
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"_provenance": provenance_header(args.seed)}) + "\n")
                for art, src in picked:
                    f.write(json.dumps({
                        "id": f"db-{art.id}",
                        "lang": lang,
                        "source": src,
                        "url": art.url,
                        "label": None,
                        "title": art.title or "",
                        "text": art.content or "",
                    }, ensure_ascii=False) + "\n")
            print(f"{lang}: {len(picked)} of {len(recs)} articles -> {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
