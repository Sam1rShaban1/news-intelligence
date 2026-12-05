"""Embeddings worker — computes text embeddings for analyzed articles (VPS tier).

Runs as its own service (`python -m src.workers.embeddings_service`). For each analyzed
article without an embedding it computes one (real model on VPS, deterministic fallback
otherwise) and stores it, enabling semantic / nearest-neighbour search.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import select, update

from config.settings import settings
from src.db.models.article import Article
from src.db.session import SessionLocal
from src.nlp.embeddings import MAX_EMBED_CHARS, get_embedder
from src.workers.lifecycle import WorkerConfig, install_signal_handlers, run_loop

logger = logging.getLogger(__name__)


def run_embeddings_cycle(config: WorkerConfig, batch_size: int = 64) -> int:
    """One pass: embed analyzed articles that have no embedding yet. Returns count."""
    embedder = get_embedder()
    if embedder.name == "hashing" and not settings.embeddings_allow_hashing:
        # Hashing vectors are not comparable with model vectors; persisting them
        # silently degrades semantic search until every row is recomputed.
        logger.error("Embedding model unavailable (fastembed missing?); not writing vectors")
        return 0
    with SessionLocal() as db:
        rows = db.execute(
            select(Article.id, Article.title, Article.summary, Article.content)
            .where(Article.status == "analyzed", Article.embedding.is_(None))
            .order_by(Article.id.desc())  # newest first: most likely to be searched
            .limit(batch_size)
        ).all()
        if not rows:
            return 0
        texts = [
            " ".join(p for p in (r.title, r.summary, (r.content or "")[:MAX_EMBED_CHARS]) if p)
            or " "
            for r in rows
        ]
        vectors = embedder.embed(texts)
        now = datetime.now(timezone.utc)
        db.execute(
            update(Article),
            [
                {"id": r.id, "embedding": v, "embedded_at": now}
                for r, v in zip(rows, vectors)
            ],
        )
        db.commit()
    return len(rows)


def run_embeddings_worker_loop(config: WorkerConfig | None = None) -> None:
    """Main loop — runs until shutdown signal."""
    if not settings.feature_embeddings:
        logger.warning("FEATURE_EMBEDDINGS is disabled — embeddings worker will not run. Exiting.")
        return
    config = config or WorkerConfig()
    run_loop("Embeddings worker", lambda: run_embeddings_cycle(config), config.poll_interval)



def main() -> None:
    install_signal_handlers()
    logger.info("Embeddings worker starting...")
    run_embeddings_worker_loop()


if __name__ == "__main__":
    main()
