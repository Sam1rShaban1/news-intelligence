"""Worker lifecycle management — graceful shutdown and configuration."""

import logging
import signal
from dataclasses import dataclass
from threading import Event

logger = logging.getLogger(__name__)


@dataclass
class WorkerConfig:
    poll_interval: int = 5  # seconds between polls
    batch_size: int = 30  # articles per claim
    zombie_timeout_minutes: int = 5  # stuck task threshold
    max_retries: int = 3

    def __post_init__(self) -> None:
        """Normalize worker timing values from env/config to integer seconds."""
        self.poll_interval = int(self.poll_interval)
        self.batch_size = int(self.batch_size)
        self.zombie_timeout_minutes = int(self.zombie_timeout_minutes)
        self.max_retries = int(self.max_retries)


shutdown_event = Event()


def handle_shutdown(signum: int, frame: object) -> None:
    logger.info("Received signal %s, shutting down gracefully...", signal.Signals(signum).name)
    shutdown_event.set()


def install_signal_handlers() -> None:
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)


def is_shutdown_requested() -> bool:
    return shutdown_event.is_set()


def wait_for_shutdown(seconds: float | None = None) -> bool:
    """Sleep up to `seconds` (forever if None), waking immediately on shutdown.

    Returns True if shutdown was requested. Use this instead of polling
    `is_shutdown_requested()` in a loop, which spins a CPU core.
    """
    return shutdown_event.wait(seconds)


def run_loop(name: str, cycle, poll_interval: float) -> None:
    """Run `cycle()` until shutdown.

    `cycle` returns the amount of work done. When it did work, the next cycle
    starts immediately (drain the backlog); when idle, sleep `poll_interval`
    seconds (interruptible by shutdown). Exceptions are logged and backed off.
    """
    logger.info("%s started, polling every %ss when idle", name, poll_interval)
    while not is_shutdown_requested():
        try:
            done = cycle()
        except Exception as e:  # keep the worker alive; DB blips etc.
            logger.error("%s cycle error: %s", name, e, exc_info=True)
            done = 0
        if done:
            logger.info("%s cycle: %d processed", name, done)
        else:
            wait_for_shutdown(poll_interval)
    logger.info("%s stopped", name)
