"""The `jobs` feature's runtime (`hooks.jobs`): the queue driver, the clock, the running job's
progress, and queuing a job once the transaction that dispatched it has committed."""

import asyncio
import logging
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable, Generator, Iterable
from contextlib import AbstractAsyncContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, Protocol

from bast._context import Context
from bast.errors import ConfigurationError, logged
from bast.events import register_builtin
from bast.hooks import get_hooks
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import Envelope, JobStatus
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.jobs.schedule import Schedule

logger = logging.getLogger("bast.jobs")

QUEUE_EVENT: Final = "bast.jobs.queue"
"""The event a job dispatched inside a context is emitted as; its handler queues it after commit."""


class JobRunLike(Protocol):
    """What the worker sets on a job run's instrumentation before it ends."""

    state: str


class JobInstrumentsLike(Protocol):
    """What the jobs code calls on the `observability` feature's job instruments; it never imports OpenTelemetry."""

    def run(self, envelope: Envelope) -> AbstractAsyncContextManager[JobRunLike]: ...

    def enqueued(self, name: str) -> None: ...


instruments: JobInstrumentsLike | None = None
"""The job instruments, set by the `observability` feature when the app has `jobs`; None leaves the worker and
`enqueue` exactly as they are without it."""


def set_instruments(value: JobInstrumentsLike | None) -> None:
    """Install (or, with None, remove) the job instruments."""
    global instruments
    instruments = value


def current_instruments() -> JobInstrumentsLike | None:
    """The installed job instruments, else None."""
    return instruments


@dataclass
class _Running:
    """The job this task is running, and the status its worker last stored for this delivery. Only the
    worker holding the delivery writes a running job's status (fenced), so `status` is the stored one
    for as long as the delivery is held: the worker settles from it instead of reading it back.
    Progress writes take `lock`, so concurrent ones (tasks the job started) are stored and recorded
    here in the same order."""

    driver: QueueDriver
    envelope: Envelope
    status: JobStatus
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_running: ContextVar[_Running | None] = ContextVar("bast_running_job", default=None)


def current_job() -> tuple[str, str, int] | None:
    """`(name, job_id, attempt)` of the job this task is running, else None. `attempt` counts from 1."""
    running = _running.get()
    if running is None:
        return None
    return running.envelope.name, running.envelope.job_id, running.envelope.attempt + 1


def running_envelope() -> Envelope | None:
    """The envelope of the job this task is running (its signature checked before the run), else None."""
    running = _running.get()
    return None if running is None else running.envelope


class JobsRuntime:
    """What `hooks.jobs` holds with the `jobs` feature on: the queue driver and the clock (seconds)
    that job times are taken from."""

    def __init__(self, driver: QueueDriver, *, clock: Callable[[], float] = time.time) -> None:
        self.driver = driver
        self.clock = clock
        self.schedule: tuple[Schedule, ...] = ()
        """The checked entries of `config/schedule.py` (set when the app is built)."""

    async def enqueue(self, envelope: Envelope) -> bool:
        """Push the job with its `queued` status, in one step: a failed push leaves no status.
        False if a job with its id already existed (nothing was stored)."""
        pushed = await self.driver.push(envelope, status=JobStatus.queued(envelope))
        if pushed and instruments is not None:
            instruments.enqueued(envelope.name)
        return pushed

    async def progress(self, done: int, total: int | None, note: str | None) -> None:
        """Record the running job's progress in its status (`Context.progress`)."""
        running = _running.get()
        if running is None:
            raise ConfigurationError("progress is only available inside a running job")
        # Fenced on the delivery: a worker whose job was delivered again elsewhere writes nothing.
        async with running.lock:
            status = replace(running.status, state="running", done=done, total=total, note=note)
            if await running.driver.update_status(running.envelope, status):
                running.status = status

    def chunks[T](self, ctx: Context, rows: Iterable[T] | AsyncIterable[T], size: int) -> AsyncIterator[list[T]]:
        """The running job's chunked loop over `rows` (`Context.chunks`; see `bast.jobs.chunks`).
        ConfigurationError outside a running job."""
        running = _running.get()
        if running is None:
            raise ConfigurationError("chunks is only available inside a running job")
        from bast.jobs.chunks import open_loop  # bast.jobs.chunks imports this module

        return open_loop(ctx, running, rows, size)

    async def close(self) -> None:
        await self.driver.close()


@contextmanager
def running_job(driver: QueueDriver, envelope: Envelope, status: JobStatus) -> Generator[_Running]:
    """Inside, `envelope` is the job (delivery) this task is running, `status` the one its worker
    stored for it: its progress goes to its status. Yields the running job, whose `status` follows
    every progress write that went through."""
    running = _Running(driver, envelope, status)
    token = _running.set(running)
    try:
        yield running
    finally:
        _running.reset(token)


async def status_of(driver: QueueDriver, envelope: Envelope) -> JobStatus:
    """The job's stored status; if there is none, or it cannot be read, the status `envelope` was
    queued with (so a corrupt status never stops a job from running or being settled)."""
    try:
        status = await driver.get_status(envelope.job_id)
    except ValueError:
        status = None
    return status or JobStatus.queued(envelope)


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
            extra=logged(exc, job=envelope.name, job_id=envelope.job_id),
        )  # fmt: skip


def register_handler() -> None:
    """Queue jobs dispatched inside a context once it commits (the `jobs` module's install; idempotent)."""
    register_builtin(QUEUE_EVENT, _queue_after_commit)
