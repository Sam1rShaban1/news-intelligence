"""Scheduler — periodically triggers article discovery for all enabled sources."""

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import settings
from src.workers.fetch import run_fetch_cycle
from src.workers.lifecycle import WorkerConfig, wait_for_shutdown
from src.workers.link_wikidata import run_link_wikidata
from src.workers.merge_wikidata import run_merge_wikidata

logger = logging.getLogger(__name__)


def _scheduled_fetch() -> None:
    """Called by APScheduler on each interval."""
    logger.info("Scheduled fetch triggered")
    try:
        count = run_fetch_cycle(WorkerConfig())
        logger.info("Scheduled fetch completed: %d new articles", count)
    except Exception as e:
        logger.error("Scheduled fetch failed: %s", e, exc_info=True)


def _scheduled_link() -> None:
    """Periodically resolve unlinked entities to Wikidata (non-fatal)."""
    try:
        linked = run_link_wikidata()
        logger.info("Scheduled Wikidata linking done: %d linked", linked)
        # Collapse nodes that now share a Q-id (e.g. shkup / skopje) so the graph
        # reflects one entity instead of two synonyms.
        merged = run_merge_wikidata()
        logger.info("Scheduled Wikidata merge done: %d groups merged", merged)
    except Exception as e:
        logger.error("Scheduled Wikidata linking/merge failed: %s", e, exc_info=True)


def run_scheduler(config: WorkerConfig | None = None) -> None:
    """
    Start APScheduler and run until shutdown.
    On startup, does an immediate fetch. Then repeats every `scan_interval_minutes`.
    Wikidata entity linking runs on a slower cadence.
    """
    config = config or WorkerConfig()

    # Immediate first fetch
    logger.info("Running initial fetch on startup...")
    try:
        count = run_fetch_cycle(config)
        logger.info("Startup fetch complete: %d new articles", count)
    except Exception as e:
        logger.error("Startup fetch failed: %s", e, exc_info=True)

    # Set up periodic scheduler
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        _scheduled_fetch,
        trigger=IntervalTrigger(minutes=settings.scan_interval_minutes),
        id="periodic_fetch",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _scheduled_link,
        trigger=IntervalTrigger(minutes=30),
        id="periodic_wikidata_link",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    logger.info(
        "Scheduler started — fetching every %d minutes, Wikidata linking every 30 minutes",
        settings.scan_interval_minutes,
    )

    wait_for_shutdown()

    scheduler.shutdown(wait=False)
    logger.info("Scheduler stopped")
