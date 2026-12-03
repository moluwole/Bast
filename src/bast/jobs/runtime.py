"""The `jobs` feature's runtime (`hooks.jobs`): the queue driver, the clock, the running job's
progress, and queuing a job once the transaction that dispatched it has committed."""

import logging
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Final

from bast.errors import ConfigurationError
from bast.events import register_builtin
from bast.hooks import get_hooks
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import Envelope, JobStatus
from bast.settings import Settings

logger = logging.getLogger("bast.jobs")

QUEUE_EVENT: Final = "bast.jobs.queue"
"""The event a job dispatched inside a context is emitted as; its handler queues it after commit."""


@dataclass(frozen=True)
class _Running:
    driver: QueueDriver
    job_id: str


_running: ContextVar[_Running | None] = ContextVar("bast_running_job", default=None)


class JobsRuntime:
    """What `hooks.jobs` holds with the `jobs` feature on: the queue driver and the clock (seconds)
    that job times are taken from."""

    def __init__(self, driver: QueueDriver, *, clock: Callable[[], float] = time.time) -> None:
        self.driver = driver
        self.clock = clock

    async def enqueue(self, envelope: Envelope) -> None:
        """Push the job with its `queued` status, in one step: a failed push leaves no status."""
        await self.driver.push(envelope, status=JobStatus.queued(envelope))

    async def progress(self, done: int, total: int | None, note: str | None) -> None:
        """Record the running job's progress in its status (`Context.progress`)."""
        running = _running.get()
        if running is None:
            raise ConfigurationError("progress is only available inside a running job")
        status = await running.driver.get_status(running.job_id)
        if status is not None:
            await running.driver.set_status(replace(status, done=done, total=total, note=note))

    async def close(self) -> None:
        await self.driver.close()


@contextmanager
def running_job(driver: QueueDriver, job_id: str) -> Generator[None]:
    """Inside, `job_id` is the job this task is running (its progress goes to its status)."""
    token = _running.set(_Running(driver, job_id))
    try:
        yield
    finally:
        _running.reset(token)


def runtime() -> JobsRuntime:
    """The installed jobs runtime; ConfigurationError when the app has no `jobs` feature."""
    installed = get_hooks().jobs
    if not isinstance(installed, JobsRuntime):
        raise ConfigurationError("this needs the 'jobs' feature: add it to features in config/app.py")
    return installed


def build_runtime(settings: Settings) -> JobsRuntime:
    """The runtime for `settings.queue_driver`: Redis at `REDIS_URL` (closed by `close`), or the
    in-process queue."""
    clock = time.time
    driver: QueueDriver
    if settings.queue_driver == "redis":
        if settings.redis_url is None:
            raise ConfigurationError("QUEUE_DRIVER=redis needs REDIS_URL: set it in the environment or .env")
        from bast.jobs.drivers.redis import RedisDriver

        driver = RedisDriver(
            settings.redis_url.get_secret_value(),
            status_retention=settings.job_status_retention,
            visibility_margin=settings.job_visibility_margin,
            clock=clock,
        )
    else:
        from bast.jobs.drivers.memory import MemoryDriver

        driver = MemoryDriver(
            status_retention=settings.job_status_retention,
            visibility_margin=settings.job_visibility_margin,
            clock=clock,
        )
    return JobsRuntime(driver, clock=clock)


async def _queue_after_commit(envelope: Envelope) -> None:
    try:
        await runtime().enqueue(envelope)
    except Exception as exc:
        # Never the inputs: they may hold anything the caller sent.
        logger.error(
            "Could not queue job %s (id %s) on queue %r: %s",
            envelope.name, envelope.job_id, envelope.queue, type(exc).__name__,
        )  # fmt: skip


def register_handler() -> None:
    """Queue jobs dispatched inside a context once it commits (the `jobs` module's install; idempotent)."""
    register_builtin(QUEUE_EVENT, _queue_after_commit)
