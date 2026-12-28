"""The worker loop behind `panther worker` (and the reserve step `run_pending` shares).

`work` runs `concurrency` loops, each reserving a job from the queues and running it to its end
(`bast.jobs.runner.run_one`, which bounds it by its own timeout). It stops when `stop` is set: the
loops stop reserving, and every job already running finishes first.

A reserve that raises (Redis restarting, a network blip) never stops a worker: the error is
logged by class name only (its message can hold the Redis URL), and the loop waits a moment,
longer on every consecutive failure, then tries again. A run that raises (the queue could not be
written to while settling the job) is logged and the loop goes on: the job is delivered again once
its deadline passes.
"""

import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from typing import Final

from bast.errors import logged
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import Envelope
from bast.jobs.runner import run_one
from bast.jobs.runtime import JobsRuntime, current_instruments

logger = logging.getLogger("bast.jobs")

RESERVE_WAIT: Final = 1.0
"""Seconds a worker loop waits for a job before it checks whether it should stop."""
ERROR_BACKOFF: Final = 0.5
"""Seconds to wait after a reserve fails; doubled for every consecutive failure."""
MAX_ERROR_BACKOFF: Final = 10.0
MAX_CONSECUTIVE_FAILURES: Final = 3
"""How many consecutive failed reserves make `run_pending` (which has nothing to wait for) give up."""

_UNSAFE: Final = re.compile(r"[^\w.:/@+=-]")
_MAX_FIELD: Final = 200


class QueueUnavailable(RuntimeError):
    """The queue could not be reached (`run_pending` gave up after repeated failures). Carries no
    message from the failure: it can hold the Redis URL."""


def clean(text: str, *, whole: bool = False) -> str:
    """`text` fit for one output line: whitespace and control characters (an envelope's name and id
    are not checked before a worker prints them) become "?", and it is cut short (unless `whole`)."""
    cleaned = _UNSAFE.sub("?", text)
    return cleaned if whole else cleaned[:_MAX_FIELD]


def error_delay(failures: int) -> float:
    """Seconds to wait after `failures` consecutive failed reserves (at least 1)."""
    return min(ERROR_BACKOFF * 2 ** (failures - 1), MAX_ERROR_BACKOFF)


async def reserve(
    driver: QueueDriver, queues: Sequence[str], *, wait: float, failures: int
) -> tuple[Envelope | None, int]:
    """`driver.reserve`, never raising: the job (or None) and the number of consecutive failures
    so far (0 after a reserve that worked)."""
    try:
        return await driver.reserve(queues, wait=wait), 0
    except Exception as exc:
        # Never the message (it can hold the Redis URL), never a traceback.
        logger.error("Could not reserve a job from %s: %s", ", ".join(queues), type(exc).__name__, extra=logged(exc))
        return None, failures + 1


async def finished_status(driver: QueueDriver, envelope: Envelope) -> tuple[str, int]:
    """`(state, attempts)` of a job `run_one` has settled; `("unknown", attempts so far)` if the status is unreadable."""
    try:
        status = await driver.get_status(envelope.job_id)
    except Exception:  # a status that cannot be read: the line still says the job ended
        status = None
    return ("unknown", envelope.attempt + 1) if status is None else (status.state, status.attempts)


def finished_line(envelope: Envelope, state: str, attempts: int) -> str:
    """`<name> <id> <state> attempts=<n>` for a settled job: never its inputs."""
    return f"{clean(envelope.name)} {clean(envelope.job_id)} {state} attempts={attempts}"


async def _outcome(jobs: JobsRuntime, envelope: Envelope) -> tuple[str, int]:
    """Run `envelope` to its end: `(state, attempts)` as it was settled. A success is the status the
    job was acknowledged with (not read back); anything else is read (`finished_status`)."""
    settled = await run_one(jobs.driver, envelope, clock=jobs.clock)
    if settled is not None:
        return settled.state, settled.attempts
    return await finished_status(jobs.driver, envelope)


async def _settle(jobs: JobsRuntime, envelope: Envelope) -> str:
    """Run `envelope` to its end and return its `finished_line`; with the `observability` feature, inside the job's
    span, whose state is the line's."""
    instruments = current_instruments()
    if instruments is None:
        return finished_line(envelope, *await _outcome(jobs, envelope))
    async with instruments.run(envelope) as job:
        state, attempts = await _outcome(jobs, envelope)
        job.state = state
    return finished_line(envelope, state, attempts)


async def work(
    jobs: JobsRuntime,
    queues: Sequence[str],
    *,
    concurrency: int,
    stop: asyncio.Event,
    report: Callable[[str], None],
    wait: float = RESERVE_WAIT,
) -> None:
    """Serve `queues` with `concurrency` loops until `stop` is set, calling `report` with
    `finished_line` after every job."""
    await asyncio.gather(*(_loop(jobs, queues, stop, report, wait) for _ in range(concurrency)))


async def _loop(
    jobs: JobsRuntime, queues: Sequence[str], stop: asyncio.Event, report: Callable[[str], None], wait: float
) -> None:
    failures = 0
    while not stop.is_set():
        envelope, failures = await reserve(jobs.driver, queues, wait=wait, failures=failures)
        if envelope is None:
            if failures:
                await _pause(stop, error_delay(failures))
            continue
        try:
            line = await _settle(jobs, envelope)
        except Exception as exc:
            logger.error(
                "Job %s (id %s) could not be settled: %s",
                clean(envelope.name), clean(envelope.job_id), type(exc).__name__, extra=logged(exc),
            )  # fmt: skip
            await _pause(stop, error_delay(1))
            continue
        try:
            report(line)
        except Exception as exc:  # a closed stdout says nothing about the job, which is settled
            logger.error("Could not report job %s: %s", clean(envelope.job_id), type(exc).__name__, extra=logged(exc))


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    """Sleep `seconds`, or until `stop` is set."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass
