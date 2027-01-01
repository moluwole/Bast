"""The `jobs` feature: queue an action to run later, in a worker, with the caller's rights.

`Job` (also `bast.Job`) declares one; `Schedule` and the cron helpers (`daily`, `weekly`, `hourly`,
`monthly`, `every_minutes`; also in `bast`) declare a recurring one in `config/schedule.py`; `run_pending` runs the due jobs of the in-process queue
(`QUEUE_DRIVER=memory`), for tests and scripts.
"""

import asyncio
from collections.abc import Sequence

from bast.jobs import actions as actions  # registers `job_status` and its policies
from bast.jobs.chunks import DeliveryLost, Resumable
from bast.jobs.cron import daily, every_minutes, hourly, monthly, weekly
from bast.jobs.job import Job
from bast.jobs.runner import run_one
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule
from bast.jobs.worker import MAX_CONSECUTIVE_FAILURES, QueueUnavailable, error_delay, reserve

__all__ = [
    "DeliveryLost",
    "Job",
    "QueueUnavailable",
    "Resumable",
    "Schedule",
    "daily",
    "every_minutes",
    "hourly",
    "monthly",
    "run_pending",
    "weekly",
]


async def run_pending(*, queues: Sequence[str] = ("default",)) -> int:
    """Reserve and run every due job of `queues` until none is left; return how many ran. A job
    retried with a backoff, or queued with a delay, is not due until the runtime's clock reaches
    it. Raises `QueueUnavailable` (no message from the failure, which can hold the Redis URL) when
    the queue keeps failing, so "Redis is down" is not mistaken for "nothing is due"."""
    jobs = runtime()
    ran = failures = 0
    while True:
        # A reserve that raises is logged and tried again after a pause; a queue that keeps failing
        # raises `QueueUnavailable` rather than looping for ever.
        envelope, failures = await reserve(jobs.driver, queues, wait=0, failures=failures)
        if envelope is None:
            if not failures:
                return ran
            if failures >= MAX_CONSECUTIVE_FAILURES:
                raise QueueUnavailable(f"the queue could not be reached ({ran} jobs ran first)") from None
            await asyncio.sleep(error_delay(failures))
            continue
        await run_one(jobs.driver, envelope, clock=jobs.clock)
        ran += 1
