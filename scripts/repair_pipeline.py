#!/usr/bin/env python
"""Repair articles processed while a model was missing (e.g. the pi image ran on
the VPS because the publish workflow tagged it `latest`).

  --ner         requeue `analyzed` articles that have no entity mentions back to
                `sentiment_done`, so the NER service processes them again
                (graph rebuilds are idempotent, so this is safe to repeat)
  --embeddings  clear all embeddings so the embeddings worker recomputes them
                with the real model (hashing-fallback vectors cannot be told
                apart from real ones)

Sentiment is repaired separately with scripts/rescore_articles.py. Run with the
VPS image deployed, so the models are actually present:

    docker compose run --rm worker scripts/repair_pipeline.py --ner --embeddings --dry-run
    docker compose run --rm worker scripts/repair_pipeline.py --ner --embeddings
"""

import argparse
import logging
import sys

from sqlalchemy import text

from src.db.session import SessionLocal

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

_NO_ENTITIES = (
    "status = 'analyzed'"
    " AND NOT EXISTS (SELECT 1 FROM entities e WHERE e.article_id = articles.id)"
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ner", action="store_true")
    ap.add_argument("--embeddings", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not (args.ner or args.embeddings):
        ap.error("choose --ner and/or --embeddings")

    with SessionLocal() as db:
        if args.ner:
            n = db.execute(text(f"SELECT count(*) FROM articles WHERE {_NO_ENTITIES}")).scalar()
            logger.info("Analyzed articles without entities: %d", n)
            if not args.dry_run:
                db.execute(text(
                    "UPDATE articles SET status = 'sentiment_done', retry_count = 0,"
                    f" started_at = NULL, error_message = NULL WHERE {_NO_ENTITIES}"
                ))
                logger.info("Requeued %d articles for NER", n)
        if args.embeddings:
            n = db.execute(
                text("SELECT count(*) FROM articles WHERE embedding IS NOT NULL")
            ).scalar()
            logger.info("Articles with an embedding: %d", n)
            if not args.dry_run:
                db.execute(text("UPDATE articles SET embedding = NULL, embedded_at = NULL"))
                logger.info("Cleared %d embeddings", n)
        if args.dry_run:
            db.rollback()
            logger.info("Dry run: no changes made")
        else:
            db.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
