"""Sentiment worker — scores extracted articles and hands them to the NER service."""

import logging
from datetime import datetime, timezone

from src.db.models.article import Article
from src.db.session import SessionLocal
from src.nlp.analyze import analyze_batch
from src.workers.claim import claim_batch
from src.workers.lifecycle import WorkerConfig, run_loop

logger = logging.getLogger(__name__)


def claim_articles(session, config: WorkerConfig) -> list[Article]:
    """Atomically claim `extracted` articles for sentiment (see src.workers.claim)."""
    return claim_batch(
        session,
        ready=["extracted"],
        in_progress="analyzing",
        order_col="extracted_at",
        batch_size=config.batch_size,
        zombie_timeout_minutes=config.zombie_timeout_minutes,
        max_retries=config.max_retries,
    )


def _fail(session, article: Article, err: Exception, config: WorkerConfig) -> None:
    article.retry_count += 1
    article.error_message = str(err)[:500]
    article.started_at = None
    if article.retry_count >= config.max_retries:
        article.status = "failed"
        logger.warning("Failed after %d retries: %s", article.retry_count, article.url)
    else:
        article.status = "extracted"  # back in the queue
    session.commit()


def run_analyze_cycle(config: WorkerConfig) -> int:
    """One cycle: claim a batch, score it in one model call, persist results."""
    with SessionLocal() as session:
        articles = claim_articles(session, config)
        if not articles:
            return 0

        try:
            results = analyze_batch(articles)
        except Exception as e:  # whole-batch inference failure -> per-article retry
            for article in articles:
                _fail(session, article, e, config)
            return 0

        now = datetime.now(timezone.utc)
        for article, res in zip(articles, results):
            article.language = res["language"]
            article.sentiment_score = res["sentiment"]["score"]
            article.sentiment_label = res["sentiment"]["label"]
            article.status = "sentiment_done"
            article.analyzed_at = now
            article.error_message = None
            article.started_at = None
            article.retry_count = 0  # fresh budget for the NER stage
        session.commit()
        return len(articles)


def run_analyze_worker_loop(config: WorkerConfig | None = None) -> None:
    """Main loop — runs until shutdown signal."""
    config = config or WorkerConfig()
    run_loop("Sentiment worker", lambda: run_analyze_cycle(config), config.poll_interval)
