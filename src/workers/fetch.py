"""Fetch worker — discovers articles from enabled sources and inserts them."""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from sqlalchemy import select

from src.collector.dedup import compute_url_hash
from src.collector.fetcher import discover_articles
from src.db.models.article import Article
from src.db.models.source import Source
from src.db.session import SessionLocal
from src.nlp.language import detect_language
from src.workers.lifecycle import WorkerConfig, is_shutdown_requested

logger = logging.getLogger(__name__)

# Network discovery is the slow part of a fetch cycle (per-source HTTP). Run it
# concurrently; DB writes stay sequential in the main thread (sessions aren't
# thread-safe).
FETCH_CONCURRENCY = 8


def run_fetch_cycle(config: WorkerConfig) -> int:
    """
    One fetch cycle: discover articles from all enabled sources (concurrently),
    then insert new ones. Returns the total number of new articles discovered.
    """
    total_new = 0

    with SessionLocal() as session:
        sources = session.execute(
            select(Source).where(Source.enabled.is_(True), Source.deleted.is_(False))
        ).scalars().all()
        if not sources:
            return 0

        # Concurrent network discovery; results keyed by source id.
        results: dict[int, object] = {}
        with ThreadPoolExecutor(max_workers=FETCH_CONCURRENCY) as ex:
            futures = {ex.submit(discover_articles, s): s for s in sources}
            for fut in as_completed(futures):
                s = futures[fut]
                try:
                    results[s.id] = fut.result()
                except Exception as e:  # discovery error -> handled below
                    results[s.id] = e

        # Sequential DB processing (thread-safe single session).
        for source in sources:
            try:
                entries = results.get(source.id)
                if isinstance(entries, Exception):
                    raise entries
                count = _process_source(session, source, entries or [])
                total_new += count
                source.last_scanned_at = datetime.now(timezone.utc)
                source.last_error = None
            except Exception as e:
                source.error_count += 1
                source.last_error = str(e)[:500]
                logger.warning("Fetch failed for %s: %s", source.name, e)
            finally:
                session.commit()

    return total_new


def _process_source(session, source: Source, entries: list[dict]) -> int:
    """Insert new articles for a single source. Returns count of new articles."""
    if not entries:
        logger.info("No articles found for %s", source.name)
        return 0

    # One query for the whole feed instead of one per entry.
    by_hash = {compute_url_hash(e["url"]): e for e in entries}
    known = set(
        session.execute(
            select(Article.url_hash).where(Article.url_hash.in_(list(by_hash)))
        ).scalars()
    )

    new_count = 0
    for url_hash, entry in by_hash.items():
        if is_shutdown_requested():
            break
        if url_hash in known:
            continue
        url = entry["url"]

        article = Article(
            source_id=source.id,
            url=url,
            url_hash=url_hash,
            title=entry.get("title") or None,
            author=entry.get("author"),
            published_date=entry.get("published_date"),
            summary=entry.get("summary"),
            language=detect_language(f"{entry.get('title') or ''} {entry.get('summary') or ''}"),
            status="new",
        )
        session.add(article)
        new_count += 1

    if new_count > 0:
        session.commit()
        source.article_count += new_count
        logger.info("Discovered %d new articles for %s", new_count, source.name)

    return new_count
