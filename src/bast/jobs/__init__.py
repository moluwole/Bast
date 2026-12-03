"""The `jobs` feature: queue an action to run later, in a worker, with the caller's rights.

`Job` (also `bast.Job`) declares one; `run_pending` runs the due jobs of the in-process queue
(`QUEUE_DRIVER=memory`), for tests and scripts.
"""

from collections.abc import Sequence

from bast.jobs.job import Job
from bast.jobs.runner import run_one
from bast.jobs.runtime import runtime

__all__ = ["Job", "run_pending"]


async def run_pending(*, queues: Sequence[str] = ("default",)) -> int:
    """Reserve and run every due job of `queues` until none is left; return how many ran. A job
    retried with a backoff, or queued with a delay, is not due until the runtime's clock reaches
    it."""
    jobs = runtime()
    ran = 0
    while (envelope := await jobs.driver.reserve(queues, wait=0)) is not None:
        await run_one(jobs.driver, envelope, clock=jobs.clock)
        ran += 1
    return ran
