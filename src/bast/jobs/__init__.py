"""The `jobs` feature: queue an action to run later, in a worker, with the caller's rights.

`Job` (also `bast.Job`) declares one; `run_pending` runs the due jobs of the in-process queue
(`QUEUE_DRIVER=memory`), for tests and scripts.
"""

import asyncio
from collections.abc import Sequence

from bast.jobs.job import Job
from bast.jobs.runner import run_one
from bast.jobs.runtime import runtime
from bast.jobs.worker import MAX_CONSECUTIVE_FAILURES, error_delay, reserve

__all__ = ["Job", "run_pending"]


async def run_pending(*, queues: Sequence[str] = ("default",)) -> int:
    """Reserve and run every due job of `queues` until none is left; return how many ran. A job
    retried with a backoff, or queued with a delay, is not due until the runtime's clock reaches
    it."""
    jobs = runtime()
    ran = failures = 0
    while True:
        # A reserve that raises is logged and tried again after a pause; a queue that keeps failing
        # ends the call, so it neither raises nor loops for ever.
        envelope, failures = await reserve(jobs.driver, queues, wait=0, failures=failures)
        if envelope is None:
            if not failures:
                return ran
            if failures >= MAX_CONSECUTIVE_FAILURES:
                return ran
            await asyncio.sleep(error_delay(failures))
            continue
        await run_one(jobs.driver, envelope, clock=jobs.clock)
        ran += 1
