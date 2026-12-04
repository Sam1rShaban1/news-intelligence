#!/usr/bin/env python
"""Recompute language, sentiment and search vectors for already-processed articles.

Run once after upgrading the pipeline so historical rows match what new articles
get. It does not change pipeline status, entities or graph edges. Steps:

  * language       — fixed detector (title + lead; ASCII "I" no longer = Turkish)
  * sentiment      — batched transformer, score = P(pos) - P(neg)
  * search_vector  — normalize_text now keeps digits ("2026", "g7")
  * stories        — member count / avg sentiment / dominant label / language

Usage:
    docker compose run --rm worker scripts/rescore_articles.py [--only language,search]
"""

import argparse
import logging
import sys

from sqlalchemy import func, select

from src.db.models.article import Article
from src.db.models.story import Story
from src.db.session import SessionLocal
from src.nlp.analyze import analyze_batch
from src.nlp.normalize import normalize_text
from src.nlp.stories import _recompute

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BATCH = 64
STEPS = ("language", "sentiment", "search", "stories")


def rescore_articles(steps: set[str]) -> int:
    done, last_id = 0, 0
    with SessionLocal() as session:
        while True:
            batch = session.execute(
                select(Article)
                .where(
                    Article.id > last_id,
                    Article.status.in_(["extracted", "sentiment_done", "analyzed"]),
                )
                .order_by(Article.id)
                .limit(BATCH)
            ).scalars().all()
            if not batch:
                break
            if steps & {"language", "sentiment"}:
                for art, res in zip(batch, analyze_batch(batch)):
                    if "language" in steps:
                        art.language = res["language"]
                    if "sentiment" in steps and art.status != "extracted":
                        art.sentiment_score = res["sentiment"]["score"]
                        art.sentiment_label = res["sentiment"]["label"]
            if "search" in steps:
                for art in batch:
                    raw = f"{art.title or ''} {art.content or ''}"
                    art.search_vector = func.to_tsvector("simple", normalize_text(raw))
            last_id = batch[-1].id
            done += len(batch)
            session.commit()
            logger.info("Rescored %d articles (up to id=%d)", done, last_id)
    return done


def refresh_stories() -> int:
    n = 0
    with SessionLocal() as session:
        for story in session.execute(select(Story)).scalars():
            _recompute(session, story)
            n += 1
            if n % 200 == 0:
                session.commit()
        session.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", default=",".join(STEPS), help=f"comma list of {STEPS}")
    steps = {s.strip() for s in ap.parse_args().only.split(",") if s.strip()}
    unknown = steps - set(STEPS)
    if unknown:
        ap.error(f"unknown steps: {sorted(unknown)}")
    if steps - {"stories"}:
        logger.info("Articles rescored: %d", rescore_articles(steps))
    if "stories" in steps:
        logger.info("Stories refreshed: %d", refresh_stories())
    return 0


if __name__ == "__main__":
    sys.exit(main())
