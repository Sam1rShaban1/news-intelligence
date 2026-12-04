"""Main worker entrypoint — scheduler (feed discovery) + extract + sentiment workers."""

import logging
import sys
from concurrent.futures import ThreadPoolExecutor

from config.settings import settings
from src.scheduler.scheduler import run_scheduler
from src.workers.analyze import run_analyze_worker_loop
from src.workers.extract import run_extract_worker_loop
from src.workers.lifecycle import WorkerConfig, install_signal_handlers, wait_for_shutdown

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper()),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


def main() -> None:
    install_signal_handlers()
    logger.info("News Intelligence worker starting...")

    config = WorkerConfig(
        poll_interval=settings.poll_interval_seconds,
        batch_size=settings.batch_size,
        zombie_timeout_minutes=settings.zombie_timeout_minutes,
        max_retries=settings.max_retries,
    )

    # Feed discovery is driven by the scheduler (every scan_interval_minutes);
    # extract + sentiment drain their queues and sleep `poll_interval` when idle.
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="worker") as executor:
        futures = [
            executor.submit(run_scheduler, config),
            executor.submit(run_extract_worker_loop, config),
            executor.submit(run_analyze_worker_loop, config),
        ]
        wait_for_shutdown()
        logger.info("Shutting down worker threads...")
    for f in futures:
        if f.exception():
            logger.error("Worker thread crashed: %s", f.exception())


if __name__ == "__main__":
    main()
