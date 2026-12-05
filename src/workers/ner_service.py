"""NER service — runs GLiNER2 ONNX NER + normalization + co-occurrence graph.

This is a SEPARATE container/service from the main worker so the heavy ONNX
model never blocks fetch/extract/sentiment. It claims `sentiment_done` articles,
extracts entities, builds the knowledge graph, and marks them `analyzed`.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import select

from config.settings import settings
from src.db.models.article import Article
from src.db.session import SessionLocal
from src.nlp.graph import build_article_graph
from src.nlp.ner import extract_entities, model_available
from src.nlp.relations import build_relationships
from src.nlp.stories import assign_story
from src.workers.claim import claim_batch
from src.workers.lifecycle import (
    WorkerConfig,
    install_signal_handlers,
    is_shutdown_requested,
    run_loop,
)

logger = logging.getLogger(__name__)


def claim_articles(session, config: WorkerConfig) -> list[Article]:
    """Atomically claim `sentiment_done` articles (safe across NER replicas)."""
    return claim_batch(
        session,
        ready=["sentiment_done"],
        in_progress="ner_running",
        order_col="analyzed_at",
        batch_size=config.batch_size,
        zombie_timeout_minutes=config.zombie_timeout_minutes,
        max_retries=config.max_retries,
    )


def still_owns_claim(session, article_id: int, claimed_at) -> bool:
    """Lock the article row and confirm this worker's claim is still current.

    The NER model runs outside any row lock; if it outlived the zombie timeout,
    another replica may have reclaimed the article (new `started_at`). The row
    lock is held until commit, so once this returns True nobody can reclaim
    the article while its graph writes are in flight.
    """
    row = session.execute(
        select(Article.status, Article.started_at)
        .where(Article.id == article_id)
        .with_for_update()
    ).one_or_none()
    return row is not None and row.status == "ner_running" and row.started_at == claimed_at


def run_ner_cycle(config: WorkerConfig) -> int:
    """One NER cycle: claim a batch, extract entities, build graph.

    Each article's graph writes + status flip commit together; a failure rolls
    back only that article's writes and re-queues it.
    """
    processed = 0
    # Never claim work the model cannot do: without it extract_entities returns
    # [] and every article would be marked `analyzed` with no entities.
    if not model_available():
        logger.error("NER model unavailable; not claiming articles (wrong image tier?)")
        return 0

    with SessionLocal() as session:
        articles = claim_articles(session, config)
        # Capture claim tokens now: each commit below expires the ORM objects,
        # and a refresh would read a reclaiming worker's started_at instead.
        claimed = {a.id: a.started_at for a in articles}

        for article in articles:
            if is_shutdown_requested():
                article.status = "sentiment_done"  # release claim
                article.started_at = None
                session.commit()
                continue

            article_id, claimed_at = article.id, claimed[article.id]
            try:
                text = article.content or article.summary or article.title or ""
                raw_entities = extract_entities(text)
                if not still_owns_claim(session, article_id, claimed_at):
                    session.rollback()
                    logger.info("Claim on article %d was taken over; skipping", article_id)
                    continue
                node_map = build_article_graph(session, article.id, raw_entities)
                triples = build_relationships(
                    session, article.id, raw_entities, text, node_map=node_map
                )
                assign_story(session, article, recompute=False)

                article.status = "analyzed"
                article.analyzed_at = datetime.now(timezone.utc)
                article.error_message = None
                article.started_at = None
                article.retry_count = 0
                session.commit()
                processed += 1
                logger.debug(
                    "NER done: %s (%d entities, %d triples)",
                    article.title[:40] if article.title else article.url,
                    len(raw_entities),
                    triples,
                )

            except Exception as e:
                session.rollback()
                article.retry_count += 1
                article.error_message = str(e)[:500]
                article.started_at = None
                if article.retry_count >= config.max_retries:
                    article.status = "failed"
                    logger.warning(
                        "NER failed after %d retries: %s", article.retry_count, article.url
                    )
                else:
                    article.status = "sentiment_done"  # back in the queue
                session.commit()
                logger.debug("NER error for %s: %s", article.url, e)

    return processed


def run_ner_worker_loop(config: WorkerConfig | None = None) -> None:
    """Main loop — runs until shutdown signal."""
    if not settings.feature_ner:
        logger.warning("FEATURE_NER is disabled — NER service will not run. Exiting.")
        return
    config = config or WorkerConfig()
    run_loop("NER service", lambda: run_ner_cycle(config), config.poll_interval)


def main() -> None:
    install_signal_handlers()
    logger.info("NER service starting...")
    config = WorkerConfig(
        poll_interval=settings.ner_poll_interval,
        batch_size=settings.ner_batch_size,
        zombie_timeout_minutes=settings.ner_zombie_min,
        max_retries=settings.ner_max_retries,
    )
    run_ner_worker_loop(config)


if __name__ == "__main__":
    main()
